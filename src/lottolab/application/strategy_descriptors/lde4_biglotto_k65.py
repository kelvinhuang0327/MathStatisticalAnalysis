"""LDE4's fixed best-known Big Lotto K65 reference portfolio."""

from __future__ import annotations

from typing import ClassVar

from lottolab.application.strategy_descriptors import StrategyDescriptor
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow, PortfolioBetAdapter

TICKETS: tuple[tuple[int, ...], ...] = (
    (9, 21, 24, 34, 36, 40),
    (24, 30, 35, 37, 42, 49),
    (1, 8, 13, 38, 46, 48),
    (1, 9, 17, 29, 41, 44),
    (26, 32, 35, 36, 44, 48),
    (5, 10, 13, 18, 27, 44),
    (9, 10, 32, 33, 42, 45),
    (2, 9, 22, 28, 30, 39),
    (7, 15, 23, 32, 37, 39),
    (5, 8, 9, 19, 20, 49),
    (4, 12, 19, 30, 34, 38),
    (4, 15, 40, 41, 42, 48),
    (2, 14, 26, 27, 40, 45),
    (15, 17, 18, 19, 22, 47),
    (8, 11, 22, 37, 40, 44),
    (13, 22, 23, 25, 36, 41),
    (1, 3, 10, 35, 39, 40),
    (3, 5, 7, 31, 41, 46),
    (4, 7, 8, 17, 24, 27),
    (2, 6, 7, 19, 33, 48),
    (7, 14, 25, 44, 47, 49),
    (10, 24, 28, 31, 47, 48),
    (16, 20, 25, 34, 37, 46),
    (4, 5, 33, 36, 39, 47),
    (6, 11, 34, 41, 45, 49),
    (3, 17, 21, 25, 26, 33),
    (3, 20, 23, 27, 30, 48),
    (4, 6, 20, 28, 29, 32),
    (1, 7, 12, 20, 22, 42),
    (5, 6, 22, 24, 26, 38),
    (1, 19, 24, 25, 32, 43),
    (9, 27, 29, 37, 43, 47),
    (12, 18, 29, 33, 40, 46),
    (11, 13, 20, 24, 33, 39),
    (25, 27, 31, 38, 39, 42),
    (6, 13, 16, 30, 40, 47),
    (7, 13, 21, 28, 34, 35),
    (2, 10, 11, 15, 29, 36),
    (14, 18, 34, 39, 43, 48),
    (11, 14, 17, 30, 32, 46),
    (2, 3, 4, 13, 43, 45),
    (5, 11, 12, 25, 35, 43),
    (19, 29, 35, 39, 45, 46),
    (10, 14, 19, 36, 37, 41),
    (8, 18, 25, 28, 30, 45),
    (6, 36, 42, 43, 44, 46),
    (4, 10, 21, 22, 46, 49),
    (17, 23, 28, 38, 40, 43),
    (12, 13, 17, 26, 31, 49),
    (1, 8, 23, 26, 34, 47),
    (5, 16, 17, 37, 45, 48),
    (15, 20, 21, 31, 44, 45),
    (2, 12, 16, 23, 24, 44),
    (8, 14, 16, 31, 33, 35),
    (1, 15, 27, 28, 33, 49),
    (11, 16, 19, 26, 28, 42),
    (2, 20, 35, 38, 41, 47),
    (1, 2, 6, 18, 21, 37),
    (8, 12, 21, 27, 32, 41),
    (3, 16, 18, 36, 38, 49),
    (3, 22, 29, 31, 32, 34),
    (5, 14, 21, 23, 29, 42),
    (3, 6, 9, 12, 14, 15),
    (7, 10, 16, 26, 30, 43),
    (4, 9, 11, 18, 23, 31),
)


class _Lde4K65Adapter(PortfolioBetAdapter):
    strategy_id = "research_biglotto_fixed_best_known_layout_k65_lde4"
    strategy_name = "大樂透 固定排法參考 K65、非預測、已知最佳但未證明"
    strategy_version = "LDE4_K65_FIXED_LAYOUT_V1"
    native_ticket_count = 65
    min_history = 500
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    tickets: ClassVar[tuple[tuple[int, ...], ...]] = TICKETS

    def _predict_all(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> tuple[tuple[int, ...], ...]:
        del history, lottery_type
        return self.tickets


_FIXED_ID = "research_biglotto_fixed_best_known_layout_k65_lde4"
_PARENT_ID = "legacy_biglotto__exhaustive_nbet_benchmark__7e19a8676bfd"
_VARIANT_ID = f"{_PARENT_ID}__best_layout_lde4"
_VERSION = "LDE4_K65_FIXED_LAYOUT_V1"

DESCRIPTORS = (
    StrategyDescriptor(
        strategy_id=_FIXED_ID,
        lottery_type=LotteryType.BIG_LOTTO,
        display_name="大樂透 固定排法參考 K65、非預測、已知最佳但未證明",
        version=_VERSION,
        ticket_count=65,
        replay_entry=_Lde4K65Adapter,
        fingerprint_algorithm="fixed_reference",
    ),
    StrategyDescriptor(
        strategy_id=_VARIANT_ID,
        lottery_type=LotteryType.BIG_LOTTO,
        display_name="exhaustive_nbet_benchmark 大樂透 K65 排法版、非預測",
        version=_VERSION,
        ticket_count=65,
        replay_entry=_Lde4K65Adapter,
        fingerprint_algorithm="fixed_reference",
    ),
)
