"""Any-prize Big Lotto variants for native budgets of one to ten tickets."""

from __future__ import annotations

from dataclasses import replace

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    remap_to_best_known_layout,
)
from lottolab.application.biglotto_structural_variants import structural_strategy_id
from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    ReplayStrategyBinding,
)
from lottolab.application.other_lottery_layout_replay import layout_strategy_version
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw, ReplayStrategy, ReplayTicket
from lottolab.strategies.adapters.base import SourceNativePortfolioClosure

MAX_LAYOUT_TICKETS = 10


class BigLottoSelectionLayout:
    """Use the parent's actual Replay entry point, including seeds and variable K."""

    def __init__(self, parent: ReplayStrategyBinding) -> None:
        strategy = parent.strategy
        if not 1 <= strategy.native_ticket_count <= MAX_LAYOUT_TICKETS:
            raise ValueError("Big Lotto selection layouts require 1..10 tickets")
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
        if not 1 <= count <= MAX_LAYOUT_TICKETS:
            raise ValueError("parent budget outside 1..10")
        return count

    def get_replay_tickets(
        self, history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> tuple[ReplayTicket, ...]:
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
        if not 1 <= len(tickets) <= MAX_LAYOUT_TICKETS or any(
            t.ticket_position != i or t.special_number is not None for i, t in enumerate(tickets, 1)
        ):
            raise ValueError("invalid Big Lotto parent portfolio")
        # K1..10 have certified optimal layouts. As in msa_layout_paired_sweep,
        # use the actual K for this draw and preserve emission order for tie breaks.
        mapped = remap_to_best_known_layout(
            tuple(t.main_numbers for t in tickets), OFFICIAL_ANY_PRIZE
        )
        return tuple(ReplayTicket(i, numbers) for i, numbers in enumerate(mapped, 1))
