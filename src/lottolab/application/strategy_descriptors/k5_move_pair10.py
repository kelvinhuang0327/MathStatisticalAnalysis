"""Registered descriptors for the historical MOVE10 and PAIR10 K5 studies."""

from lottolab.application.strategy_descriptors import StrategyDescriptor
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.biglotto_move_pair10 import (
    BigLottoMove10Swap360K5Adapter,
    BigLottoPair10OverlapSwitchK5Adapter,
)

DESCRIPTORS = tuple(
    StrategyDescriptor(
        strategy_id=adapter.strategy_id,
        lottery_type=LotteryType.BIG_LOTTO,
        display_name=adapter.strategy_name,
        version=adapter.strategy_version,
        ticket_count=adapter.native_ticket_count,
        replay_entry=adapter,
        fingerprint_algorithm="k5_move_pair10",
    )
    for adapter in (
        BigLottoMove10Swap360K5Adapter,
        BigLottoPair10OverlapSwitchK5Adapter,
    )
)
