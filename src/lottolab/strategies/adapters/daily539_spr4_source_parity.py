"""Source-parity MWSC replay and its structural variant for Daily 539."""

from __future__ import annotations

from typing import cast

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow, PortfolioBetAdapter
from lottolab.strategies.adapters.cross_lottery_spr4_mwsc import source_mwsc_3bet
from lottolab.strategies.adapters.powerlotto_biglotto_core import (
    DAILY539_FIRST_ZONE_GAME,
    use_first_zone_game,
)
from lottolab.strategies.adapters.powerlotto_wave1 import P638HistoryRow
from lottolab.strategies.adapters.spr4_preserve_numbers_layout import preserve_source_numbers


class Daily539MwscSourceParityAdapter(PortfolioBetAdapter):
    """Preserve the original engine's ordering and MWSC consensus."""

    strategy_id = "t539_biglotto_mwsc_3bet__source_parity_v1"
    strategy_name = "今彩539 MWSC 3注（來源對齊修正版）"  # noqa: RUF001
    strategy_version = "v1.0+source_parity_v1"
    native_ticket_count = 3
    # The donor's shortest window is ten draws. With shorter histories it can
    # return incomplete tickets, which cannot be evaluated as 5/39 bets.
    min_history = 10
    supported_lottery_types = (LotteryType.DAILY_539,)

    def _predict_all(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> tuple[tuple[int, ...], ...]:
        # The shared first-zone formulas use only draw, date and numbers.  The
        # base adapter already validated the five-number Daily 539 rows; the
        # P638 constructor would incorrectly enforce six numbers and a second zone.
        rows = cast(tuple[P638HistoryRow, ...], history)
        with use_first_zone_game(DAILY539_FIRST_ZONE_GAME):
            return source_mwsc_3bet(rows)


class Daily539MwscSourceParityLayoutAdapter(PortfolioBetAdapter):
    """Rearrange the corrected parent without introducing new numbers."""

    strategy_id = Daily539MwscSourceParityAdapter.strategy_id + "_layout"
    parent_strategy_id = Daily539MwscSourceParityAdapter.strategy_id
    strategy_name = "今彩539 MWSC 3注（來源對齊修正版） — 結構版"  # noqa: RUF001
    strategy_version = "v1.0+source_parity_v1+layout_v1"
    native_ticket_count = 3
    min_history = Daily539MwscSourceParityAdapter.min_history
    supported_lottery_types = (LotteryType.DAILY_539,)

    def _predict_all(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> tuple[tuple[int, ...], ...]:
        parent = Daily539MwscSourceParityAdapter().get_bets(history, lottery_type)
        return preserve_source_numbers(parent)
