"""Causal Big Lotto replay wrappers for the ranked-prize structural variants."""

from __future__ import annotations

from typing import ClassVar

from lottolab.application.biglotto_layout_catalog import OFFICIAL_RANKED_PRIZE
from lottolab.application.biglotto_structural_variants import (
    structural_strategy_id,
    structural_variant,
)
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow, PortfolioBetAdapter
from lottolab.strategies.adapters.biglotto_batch16 import BigLottoCoveringStrategyResearchAdapter
from lottolab.strategies.adapters.biglotto_batch18 import BigLottoColdPool15Adapter
from lottolab.strategies.adapters.biglotto_wave2 import (
    BigLottoAutoDiscoveryAdapter,
    BigLottoHighPrizeTrendAdapter,
)
from lottolab.strategies.adapters.biglotto_wave6 import BigLottoAutoOptimizerAlphaAdapter


class BigLottoLayoutAdapter(PortfolioBetAdapter):
    """Derive the replay identity, eligibility and fixed budget from one parent."""

    strategy_id: ClassVar[str]
    strategy_name: ClassVar[str]
    strategy_version: ClassVar[str] = "v1"
    min_history: ClassVar[int]
    native_ticket_count: ClassVar[int]
    supported_lottery_types: ClassVar[tuple[LotteryType, ...]] = (LotteryType.BIG_LOTTO,)
    parent_strategy_id: ClassVar[str]
    parent_adapter_type: ClassVar[type[PortfolioBetAdapter]]

    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        parent = cls.parent_adapter_type
        cls.parent_strategy_id = parent.strategy_id
        cls.strategy_id = structural_strategy_id(parent.strategy_id)
        cls.strategy_name = f"{parent.strategy_name} — 結構版"
        cls.native_ticket_count = parent.native_ticket_count
        cls.min_history = parent.min_history

    def __init__(self) -> None:
        self._parent = self.parent_adapter_type()

    def _predict_all(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> tuple[tuple[int, ...], ...]:
        tickets = self._parent.get_bets(history, lottery_type)
        return structural_variant(self.parent_strategy_id, tickets, OFFICIAL_RANKED_PRIZE).tickets


class BigLottoAutoDiscoveryLayoutAdapter(BigLottoLayoutAdapter):
    parent_adapter_type = BigLottoAutoDiscoveryAdapter


class BigLottoAutoOptimizerAlphaLayoutAdapter(BigLottoLayoutAdapter):
    parent_adapter_type = BigLottoAutoOptimizerAlphaAdapter


class BigLottoCoveringStrategyResearchLayoutAdapter(BigLottoLayoutAdapter):
    parent_adapter_type = BigLottoCoveringStrategyResearchAdapter


class BigLottoHighPrizeTrendLayoutAdapter(BigLottoLayoutAdapter):
    parent_adapter_type = BigLottoHighPrizeTrendAdapter


class BigLottoColdPool15LayoutAdapter(BigLottoLayoutAdapter):
    parent_adapter_type = BigLottoColdPool15Adapter


LAYOUT_ADAPTER_TYPES: tuple[type[BigLottoLayoutAdapter], ...] = (
    BigLottoAutoDiscoveryLayoutAdapter,
    BigLottoAutoOptimizerAlphaLayoutAdapter,
    BigLottoCoveringStrategyResearchLayoutAdapter,
    BigLottoHighPrizeTrendLayoutAdapter,
    BigLottoColdPool15LayoutAdapter,
)
