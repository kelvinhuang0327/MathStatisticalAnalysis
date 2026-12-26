"""EH G4 descriptors for the seven native Big Lotto K5 portfolio gates."""

from lottolab.application.biglotto_eh_k5_gates import (
    BigLottoEH03RecurrenceGateAdapter,
    BigLottoEH06EventKernelGateAdapter,
    BigLottoEH07NvarGateAdapter,
    BigLottoEH08H0PersistenceGateAdapter,
    BigLottoEH11MmdGateAdapter,
    BigLottoEH12WassersteinGateAdapter,
    BigLottoEH15ChangePointGateAdapter,
)
from lottolab.application.strategy_descriptors import StrategyDescriptor
from lottolab.domain.draws import LotteryType

_ADAPTERS = (
    BigLottoEH03RecurrenceGateAdapter,
    BigLottoEH06EventKernelGateAdapter,
    BigLottoEH07NvarGateAdapter,
    BigLottoEH08H0PersistenceGateAdapter,
    BigLottoEH11MmdGateAdapter,
    BigLottoEH12WassersteinGateAdapter,
    BigLottoEH15ChangePointGateAdapter,
)

DESCRIPTORS = tuple(
    StrategyDescriptor(
        strategy_id=adapter.strategy_id,
        lottery_type=LotteryType.BIG_LOTTO,
        display_name=adapter.strategy_name,
        version=adapter.strategy_version,
        ticket_count=adapter.native_ticket_count,
        replay_entry=adapter,
        fingerprint_algorithm="ehg4",
    )
    for adapter in _ADAPTERS
)
