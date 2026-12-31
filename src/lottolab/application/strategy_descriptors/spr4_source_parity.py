"""Source-parity descriptors for the SPR4 repaired strategies."""

from __future__ import annotations

from lottolab.application.strategy_descriptors import StrategyDescriptor
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.biglotto_spr4_source_parity import (
    BigLottoOptimizedEnsembleSourceParityAdapter,
)
from lottolab.strategies.adapters.daily539_spr4_source_parity import (
    Daily539MwscSourceParityAdapter,
    Daily539MwscSourceParityLayoutAdapter,
)

DESCRIPTORS = tuple(
    StrategyDescriptor(
        strategy_id=adapter.strategy_id,
        lottery_type=lottery,
        display_name=adapter.strategy_name,
        version=adapter.strategy_version,
        ticket_count=adapter.native_ticket_count,
        replay_entry=adapter,
        fingerprint_algorithm="spr4_source_parity",
    )
    for adapter, lottery in (
        (BigLottoOptimizedEnsembleSourceParityAdapter, LotteryType.BIG_LOTTO),
        (Daily539MwscSourceParityAdapter, LotteryType.DAILY_539),
        (Daily539MwscSourceParityLayoutAdapter, LotteryType.DAILY_539),
    )
)
