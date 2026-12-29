"""LDE4's fixed best-known Big Lotto K65 reference portfolio."""

from __future__ import annotations

from typing import ClassVar

from lottolab.application.biglotto_structural_variants import structural_strategy_id
from lottolab.application.strategy_descriptors import StrategyDescriptor
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow, PortfolioBetAdapter

TICKETS: tuple[tuple[int, ...], ...] = (
    (21, 24, 36, 38, 40, 45),
    (24, 30, 35, 37, 42, 49),
    (1, 8, 13, 38, 46, 48),
    (1, 9, 17, 29, 41, 44),
    (26, 32, 34, 40, 44, 49),
    (5, 10, 13, 18, 27, 44),
    (9, 10, 32, 33, 42, 45),
    (2, 9, 22, 28, 30, 39),
    (7, 9, 15, 26, 37, 39),
    (5, 8, 9, 19, 20, 49),
    (4, 12, 19, 30, 34, 38),
    (4, 15, 34, 40, 41, 42),
    (9, 12, 26, 27, 36, 45),
    (15, 17, 19, 22, 35, 47),
    (8, 11, 22, 37, 40, 44),
    (10, 22, 23, 25, 36, 41),
    (1, 3, 10, 35, 39, 40),
    (3, 5, 7, 31, 41, 46),
    (4, 7, 8, 17, 24, 27),
    (2, 6, 7, 19, 33, 48),
    (7, 14, 25, 38, 44, 47),
    (10, 24, 28, 31, 47, 48),
    (10, 20, 25, 34, 37, 46),
    (4, 5, 33, 36, 39, 47),
    (6, 11, 41, 45, 47, 49),
    (3, 17, 21, 25, 26, 33),
    (20, 23, 27, 30, 40, 48),
    (4, 6, 20, 28, 29, 32),
    (1, 7, 12, 20, 22, 42),
    (5, 6, 22, 24, 26, 38),
    (1, 2, 19, 24, 25, 32),
    (3, 9, 24, 27, 43, 47),
    (12, 18, 28, 33, 40, 46),
    (11, 13, 20, 24, 29, 33),
    (25, 27, 31, 38, 39, 42),
    (6, 13, 16, 30, 40, 47),
    (7, 13, 21, 28, 34, 35),
    (2, 11, 15, 32, 36, 48),
    (14, 18, 34, 39, 43, 48),
    (11, 14, 17, 30, 32, 46),
    (2, 3, 4, 13, 43, 45),
    (5, 11, 12, 25, 35, 43),
    (19, 23, 29, 35, 45, 46),
    (13, 14, 19, 36, 37, 41),
    (8, 15, 18, 25, 30, 45),
    (6, 36, 42, 43, 44, 46),
    (4, 16, 21, 22, 46, 49),
    (17, 23, 28, 37, 38, 43),
    (2, 12, 13, 17, 31, 49),
    (2, 8, 14, 23, 34, 47),
    (5, 16, 17, 37, 45, 48),
    (15, 20, 21, 31, 43, 44),
    (12, 16, 23, 24, 39, 44),
    (1, 8, 16, 31, 33, 35),
    (1, 15, 27, 28, 33, 49),
    (11, 16, 19, 26, 28, 42),
    (2, 18, 20, 26, 35, 41),
    (1, 6, 18, 21, 23, 37),
    (8, 12, 21, 32, 39, 41),
    (3, 16, 18, 32, 38, 49),
    (3, 16, 22, 29, 34, 36),
    (2, 5, 14, 21, 29, 42),
    (3, 6, 10, 12, 14, 15),
    (10, 26, 29, 30, 31, 43),
    (4, 9, 11, 18, 23, 31),
)


class _Lde4K65Adapter(PortfolioBetAdapter):
    strategy_id = "research_biglotto_fixed_best_known_layout_k65_lde4"
    strategy_name = "大樂透 固定排法參考 K65、非預測、已知最佳但未證明"
    strategy_version = "LDE4_K65_FIXED_LAYOUT_V1"
    native_ticket_count = 65
    min_history = 0
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    tickets: ClassVar[tuple[tuple[int, ...], ...]] = TICKETS

    def _predict_all(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> tuple[tuple[int, ...], ...]:
        del history, lottery_type
        return self.tickets


_FIXED_ID = "research_biglotto_fixed_best_known_layout_k65_lde4"
_PARENT_ID = "legacy_biglotto__exhaustive_nbet_benchmark__7e19a8676bfd"
_VARIANT_ID = structural_strategy_id(_PARENT_ID)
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
