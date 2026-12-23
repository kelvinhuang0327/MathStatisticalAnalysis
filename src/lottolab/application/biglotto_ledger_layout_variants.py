"""Best-known-layout replay variants for fourteen large-budget Big Lotto parents (LGV1).

Each variant runs its parent's own replay entry point and moves that draw's
tickets onto the best-known layout for the same count. The parent, its tickets
and its identity are never changed. The gain comes only from less overlap
between tickets; it says nothing about predicting a draw.

``biglotto_selection_layout`` stays capped at ten tickets: its file hash is part
of the fingerprint of every layout it already produced, so the wider cap lives
here, for the listed parents only.
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, replace
from pathlib import Path
from typing import Final, cast

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    remap_to_best_known_layout,
)
from lottolab.application.biglotto_structural_variants import structural_strategy_id
from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    ReplayStrategyBinding,
    binding_from_implementation,
)
from lottolab.application.other_lottery_layout_replay import layout_strategy_version
from lottolab.application.use_cases.replay_backfill import JsonObject, identity
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw, ReplayStrategy, ReplayTicket
from lottolab.strategies.adapters.base import SourceNativePortfolioClosure

MAX_LEDGER_LAYOUT_TICKETS: Final = 54

LEDGER_LAYOUT_PARENT_IDS: Final[tuple[str, ...]] = (
    # First batch: ticket counts that had no structural variant.
    "legacy_biglotto__backtest_biglotto_enhancements__b0bf78ef7e32",
    "legacy_biglotto__backtest_markov_repeat_exception__9bd283fca5f3",
    "legacy_biglotto__evaluate_combinations__d49d0787d0c6",
    "legacy_biglotto__backtest_biglotto_6bet_ewma__e1b5e100d254",
    "legacy_biglotto__orthogonal_diversification_benchmark__ce068c676ca5",
    "legacy_biglotto__backtest_biglotto_6bet__f5d8c03421d2",
    # Second batch.
    "legacy_biglotto__advanced_methods_benchmark__87ee0d15033c",
    "legacy_biglotto__analyze_prediction_115000019__021e1c5ede7b",
    "legacy_biglotto__backtest_structural_group__2fc42ff67ab1",
    "legacy_biglotto__hybrid_integration_benchmark__5789ca885422",
    "legacy_biglotto__zone_split_optimizer__0bf85e3e1517",
    # Third batch: recent exact expectation below random before the remap.
    "legacy_biglotto__backtest_apriori__2abb53765703",
    "legacy_biglotto__core_satellite__2e82891003b3",
    "legacy_biglotto__research_variant_history__149648f9fffc",
)

_WRAPPER = "src/lottolab/application/biglotto_ledger_layout_variants.py"
_FINGERPRINT_SOURCES = (
    _WRAPPER,
    "src/lottolab/application/historical_replay_adapters.py",
    "src/lottolab/research/b649_official_any_prize_exact.py",
    "src/lottolab/application/biglotto_structural_variants.py",
    "src/lottolab/application/biglotto_layout_catalog.py",
    "src/lottolab/application/biglotto_best_layout.py",
    "src/lottolab/application/biglotto_searched_layouts.py",
    "src/lottolab/application/b649_sealed_geometry_portfolio.py",
)


class BigLottoLedgerLayout:
    """Remap one parent's tickets for one draw onto the best-known layout."""

    def __init__(self, parent: ReplayStrategyBinding) -> None:
        strategy = parent.strategy
        if not 1 <= strategy.native_ticket_count <= MAX_LEDGER_LAYOUT_TICKETS:
            raise ValueError("Big Lotto ledger layouts require 1..54 tickets")
        self.parent = strategy
        self._replay = BigLottoReplayAdapter((parent,))
        self.strategy_id = structural_strategy_id(strategy.strategy_id)
        self.strategy_version = layout_strategy_version(strategy.strategy_version)
        self.strategy_name = f"{strategy.strategy_name} — 結構版"
        self.min_history = strategy.min_history
        self.native_ticket_count = strategy.native_ticket_count

    def _blind_target(self, history: tuple[ReplayDraw, ...], target: ReplayDraw) -> ReplayDraw:
        if target.lottery_type is not LotteryType.BIG_LOTTO or any(
            draw.lottery_type is not LotteryType.BIG_LOTTO or draw.sort_key >= target.sort_key
            for draw in history
        ):
            raise ValueError("layout requires strictly earlier Big Lotto history")
        if len(history) < self.min_history:
            raise ValueError("insufficient history for layout parent")
        return replace(target, main_numbers=(0,), special_number=None)

    def expected_native_ticket_count(
        self, strategy: ReplayStrategy, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> int:
        if strategy.strategy_id != self.strategy_id:
            raise ValueError("layout strategy identity mismatch")
        count = self._replay.expected_native_ticket_count(
            self.parent, history, self._blind_target(history, target)
        )
        if not 1 <= count <= MAX_LEDGER_LAYOUT_TICKETS:
            raise ValueError("parent budget outside 1..54")
        return count

    def get_replay_tickets(
        self, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> tuple[ReplayTicket, ...]:
        # Other parent closures (typed closure, insufficient history) pass through
        # unchanged, so the variant always has the same cell status as its parent.
        try:
            tickets = self._replay.generate(
                self.parent, history, self._blind_target(history, target)
            )
        except SourceNativePortfolioClosure as exc:
            # The controller verifies the closure identity and both ticket counts.
            if exc.strategy_id != self.parent.strategy_id:
                raise
            raise SourceNativePortfolioClosure(
                strategy_id=self.strategy_id,
                expected_ticket_count=exc.expected_ticket_count,
                actual_ticket_count=exc.actual_ticket_count,
            ) from exc
        if not 1 <= len(tickets) <= MAX_LEDGER_LAYOUT_TICKETS or any(
            t.ticket_position != i or t.special_number is not None for i, t in enumerate(tickets, 1)
        ):
            raise ValueError("invalid Big Lotto parent portfolio")
        # Use this draw's actual ticket count and keep emission order for tie breaks.
        mapped = remap_to_best_known_layout(
            tuple(t.main_numbers for t in tickets), OFFICIAL_ANY_PRIZE
        )
        return tuple(ReplayTicket(i, numbers) for i, numbers in enumerate(mapped, 1))


def add_ledger_layout_variants(
    bindings: dict[str, ReplayStrategyBinding], accounts: JsonObject
) -> None:
    """Add the fourteen variants; every listed parent must already be bound."""
    root = Path(__file__).resolve().parents[3]
    sources = {
        relative: hashlib.sha256((root / relative).read_bytes()).hexdigest()
        for relative in _FINGERPRINT_SOURCES
    }
    for parent_id in LEDGER_LAYOUT_PARENT_IDS:
        parent = bindings.get(parent_id)
        if parent is None:
            raise ValueError(f"ledger layout parent is not bound: {parent_id}")
        strategy = parent.strategy
        layout = BigLottoLedgerLayout(parent)
        if layout.strategy_id in bindings:
            raise ValueError(f"duplicate native BIG_LOTTO strategy id: {layout.strategy_id}")
        parent_account = cast(JsonObject, accounts[parent_id])
        fingerprint = identity(
            {
                "contract": "BIG_LOTTO_OFFICIAL_ANY_PRIZE_LEDGER_LAYOUT_V1",
                "parent": asdict(strategy),
                # Ledger parents carry no strategy fingerprint; this pins their extract.
                "parent_source_sha256": parent_account.get("source_sha256"),
                "source_sha256": sources,
            }
        )
        bindings[layout.strategy_id] = binding_from_implementation(
            layout,
            behavior=strategy.behavior,
            seed_contract=strategy.seed_contract,
            fingerprint=fingerprint,
        )
        accounts[layout.strategy_id] = {
            "status": "EXECUTABLE",
            "strategy_version": layout.strategy_version,
            "source": "EXISTING_TARGET_NATIVE_REPLAY_BINDING",
            "source_module": type(layout).__module__,
            "source_sha256": sources[_WRAPPER],
            "implementation_fingerprint_source_sha256": sources,
            "parent_strategy_id": parent_id,
            "parent_strategy_version": strategy.strategy_version,
            "parent_fingerprint": strategy.fingerprint,
            "parent_source_sha256": parent_account.get("source_sha256"),
            "fingerprint": fingerprint,
            "behavior": strategy.behavior.value,
            "seed_contract": strategy.seed_contract,
            "model_version_or_null": parent_account.get("model_version_or_null"),
        }
