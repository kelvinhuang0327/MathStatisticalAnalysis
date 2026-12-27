"""Registered R9 K5 mother-strategy selector."""

from lottolab.application.strategy_descriptors import StrategyDescriptor
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.biglotto_switch_r9 import BigLottoSwitchR9Adapter

DESCRIPTORS = (
    StrategyDescriptor(
        strategy_id=BigLottoSwitchR9Adapter.strategy_id,
        lottery_type=LotteryType.BIG_LOTTO,
        display_name=BigLottoSwitchR9Adapter.strategy_name,
        version=BigLottoSwitchR9Adapter.strategy_version,
        ticket_count=BigLottoSwitchR9Adapter.native_ticket_count,
        replay_entry=BigLottoSwitchR9Adapter,
        fingerprint_algorithm="k5_switch_r9",
    ),
)
