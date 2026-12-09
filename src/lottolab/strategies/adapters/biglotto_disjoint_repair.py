"""Disjoint-ticket repair wrapper and eight BIG_LOTTO native strategy bindings.

Each repaired strategy wraps an existing BIG_LOTTO ``v0.1`` portfolio adapter,
takes only the K tickets emitted by that parent adapter for the target draw,
and converts overlapping tickets into K pairwise-disjoint 6-number tickets
using a fixed deterministic rule that never reads draw outcomes.
"""

from __future__ import annotations

from typing import ClassVar, cast

from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw, ReplayStrategy
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    InvalidOutput,
    PortfolioBetAdapter,
)
from lottolab.strategies.adapters.biglotto_apriori import BigLottoAprioriPredictorAdapter
from lottolab.strategies.adapters.biglotto_wave1 import BigLottoEchoPhase2Adapter
from lottolab.strategies.adapters.biglotto_wave2 import BigLottoHighPrizeTrendAdapter
from lottolab.strategies.adapters.biglotto_wave5 import (
    BigLottoEliteSevenAdapter,
    BigLottoSevenBetClusterAdapter,
)
from lottolab.strategies.adapters.biglotto_wave7 import BigLottoZoneBalanceFiveAdapter
from lottolab.strategies.adapters.biglotto_wave12 import BigLottoSocialWisdomPredictorAdapter
from lottolab.strategies.adapters.biglotto_wave14 import BigLottoTestPceAdapter

_NUMBER_MIN = 1
_NUMBER_MAX = 49
_TICKET_SIZE = 6
_MAX_DISJOINT_TICKETS = _NUMBER_MAX // _TICKET_SIZE
_STRATEGY_VERSION = "v1"


def repair_tickets_disjoint(
    tickets: tuple[tuple[int, ...], ...],
    *,
    expected_ticket_count: int,
) -> tuple[tuple[int, ...], ...]:
    """Convert K legal 6-number BIG_LOTTO tickets into K disjoint tickets.

    Rule:
    1. Walk ``tickets`` in original ticket order and ascending within each ticket,
       deduplicating numbers to form priority list ``L``.
    2. If ``len(L) < 6 * K``, append unused numbers from ``1..49`` ascending.
    3. Slice ``L[:6 * K]`` into ``K`` chunks of 6, each sorted ascending.
    4. Reject non-K or illegal inputs with ``InvalidOutput`` (never fabricate).
    """
    if (
        type(expected_ticket_count) is not int
        or not 1 <= expected_ticket_count <= _MAX_DISJOINT_TICKETS
    ):
        raise InvalidOutput(
            f"expected_ticket_count must be an integer in 1..{_MAX_DISJOINT_TICKETS}"
        )
    tickets_obj: object = tickets
    if type(tickets_obj) is not tuple:
        raise InvalidOutput(
            f"expected {expected_ticket_count} native tickets for disjoint repair, "
            f"got {type(tickets_obj).__name__}"
        )
    raw_tickets = cast(tuple[object, ...], tickets_obj)
    if len(raw_tickets) != expected_ticket_count:
        raise InvalidOutput(
            f"expected {expected_ticket_count} native tickets for disjoint repair, "
            f"got {len(raw_tickets)}"
        )

    priority: list[int] = []
    seen: set[int] = set()
    for ticket_index, ticket_obj in enumerate(raw_tickets):
        if type(ticket_obj) is not tuple:
            raise InvalidOutput(f"ticket {ticket_index} must be a {_TICKET_SIZE}-number tuple")
        raw_ticket = cast(tuple[object, ...], ticket_obj)
        if len(raw_ticket) != _TICKET_SIZE:
            raise InvalidOutput(f"ticket {ticket_index} must be a {_TICKET_SIZE}-number tuple")
        if not all(type(n) is int and _NUMBER_MIN <= n <= _NUMBER_MAX for n in raw_ticket):
            raise InvalidOutput(f"ticket {ticket_index} contains out-of-range or non-int number")
        validated_ticket = cast(tuple[int, ...], raw_ticket)
        if len(set(validated_ticket)) != _TICKET_SIZE:
            raise InvalidOutput(f"ticket {ticket_index} contains duplicate numbers")
        for number in sorted(validated_ticket):
            if number not in seen:
                seen.add(number)
                priority.append(number)

    needed = _TICKET_SIZE * expected_ticket_count
    if len(priority) < needed:
        for number in range(_NUMBER_MIN, _NUMBER_MAX + 1):
            if number not in seen:
                seen.add(number)
                priority.append(number)
                if len(priority) == needed:
                    break

    repaired = tuple(
        tuple(sorted(priority[offset : offset + _TICKET_SIZE]))
        for offset in range(0, needed, _TICKET_SIZE)
    )
    flattened = [number for ticket in repaired for number in ticket]
    if (
        len(repaired) != expected_ticket_count
        or len(flattened) != needed
        or len(set(flattened)) != needed
    ):
        raise InvalidOutput("disjoint repair postcondition failed")
    return repaired


class _BigLottoDisjointRepairAdapter(PortfolioBetAdapter):
    """Wrap one BIG_LOTTO v0.1 portfolio adapter with disjoint ticket repair."""

    strategy_version: ClassVar[str] = _STRATEGY_VERSION
    min_history: ClassVar[int] = 1
    supported_lottery_types: ClassVar[tuple[LotteryType, ...]] = (LotteryType.BIG_LOTTO,)
    parent_strategy_id: ClassVar[str]
    parent_adapter_type: ClassVar[type[PortfolioBetAdapter]]

    def __init__(self) -> None:
        self._parent: PortfolioBetAdapter = type(self).parent_adapter_type()
        if self._parent.strategy_id != self.parent_strategy_id:
            raise ValueError(
                f"parent adapter identity mismatch: expected {self.parent_strategy_id!r}, "
                f"got {self._parent.strategy_id!r}"
            )

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        raw_tickets = self._parent.get_bets(history, lottery_type)
        return repair_tickets_disjoint(
            raw_tickets,
            expected_ticket_count=len(raw_tickets),
        )

    def expected_native_ticket_count(
        self,
        strategy: ReplayStrategy,
        history: tuple[ReplayDraw, ...],
        target: ReplayDraw,
    ) -> int:
        """Resolve the wrapper's ticket count from its parent's causal output."""

        del strategy, target
        causal_history = tuple(
            CausalDrawRow(
                draw=draw.draw_number,
                date=draw.draw_date.isoformat(),
                numbers=draw.main_numbers,
            )
            for draw in history
        )
        return len(self._parent.get_bets(causal_history, LotteryType.BIG_LOTTO))


class BigLottoHighPrizeTrendDisjointRepairAdapter(_BigLottoDisjointRepairAdapter):
    strategy_id = "legacy_biglotto__high_prize_trend_optimizer__0fc72409150e__disjoint_repair_v1"
    strategy_name = "大樂透 High Prize Trend（7組Lambda衰減）—重疊票改互斥修正版"  # noqa: RUF001
    parent_strategy_id = "legacy_biglotto__high_prize_trend_optimizer__0fc72409150e"
    parent_adapter_type = BigLottoHighPrizeTrendAdapter
    native_ticket_count = 7


class BigLottoZoneBalanceFiveDisjointRepairAdapter(_BigLottoDisjointRepairAdapter):
    strategy_id = (
        "legacy_biglotto__predict_biglotto_115000002_zone_balance__8febca575f5d__disjoint_repair_v1"
    )
    strategy_name = "大樂透 Zone Balance 500 五位置組合—重疊票改互斥修正版"
    parent_strategy_id = "legacy_biglotto__predict_biglotto_115000002_zone_balance__8febca575f5d"
    parent_adapter_type = BigLottoZoneBalanceFiveAdapter
    native_ticket_count = 5


class BigLottoEchoPhase2DisjointRepairAdapter(_BigLottoDisjointRepairAdapter):
    strategy_id = "legacy_biglotto__predict_biglotto_echo_phase2__51c44b5c13d4__disjoint_repair_v1"
    strategy_name = "大樂透 Echo-Aware Phase 2（自適應權重，2注+3注）—重疊票改互斥修正版"  # noqa: RUF001
    parent_strategy_id = "legacy_biglotto__predict_biglotto_echo_phase2__51c44b5c13d4"
    parent_adapter_type = BigLottoEchoPhase2Adapter
    native_ticket_count = 5


class BigLottoAprioriDisjointRepairAdapter(_BigLottoDisjointRepairAdapter):
    strategy_id = "legacy_biglotto__predict_biglotto_apriori__cda690ae84c2__disjoint_repair_v1"
    strategy_name = "大樂透 Apriori 關聯規則 2-7 注—重疊票改互斥修正版"
    parent_strategy_id = "legacy_biglotto__predict_biglotto_apriori__cda690ae84c2"
    parent_adapter_type = BigLottoAprioriPredictorAdapter
    native_ticket_count = 7
    minimum_native_ticket_count = 2
    maximum_native_ticket_count = 7


class BigLottoTestPceDisjointRepairAdapter(_BigLottoDisjointRepairAdapter):
    strategy_id = "legacy_biglotto__test_pce__9c0cf22b4217__disjoint_repair_v1"
    strategy_name = "大樂透 PCE 配對共識集成預測器—重疊票改互斥修正版"
    parent_strategy_id = "legacy_biglotto__test_pce__9c0cf22b4217"
    parent_adapter_type = BigLottoTestPceAdapter
    native_ticket_count = 3


class BigLottoSevenBetClusterDisjointRepairAdapter(_BigLottoDisjointRepairAdapter):
    strategy_id = (
        "legacy_biglotto__predict_biglotto_7bets_cluster__8f55b5d94669__disjoint_repair_v1"
    )
    strategy_name = "大樂透 Cluster Pivot 7注—重疊票改互斥修正版"
    parent_strategy_id = "legacy_biglotto__predict_biglotto_7bets_cluster__8f55b5d94669"
    parent_adapter_type = BigLottoSevenBetClusterAdapter
    native_ticket_count = 7


class BigLottoSocialWisdomDisjointRepairAdapter(_BigLottoDisjointRepairAdapter):
    strategy_id = "legacy_biglotto__social_wisdom_predictor__a00829b5d875__disjoint_repair_v1"
    strategy_name = "大樂透社群智慧預測器（8注）—重疊票改互斥修正版"  # noqa: RUF001
    parent_strategy_id = "legacy_biglotto__social_wisdom_predictor__a00829b5d875"
    parent_adapter_type = BigLottoSocialWisdomPredictorAdapter
    native_ticket_count = 8


class BigLottoEliteSevenDisjointRepairAdapter(_BigLottoDisjointRepairAdapter):
    strategy_id = "legacy_biglotto__predict_biglotto_elite7__eb46a9856446__disjoint_repair_v1"
    strategy_name = "大樂透 Elite-7 優化預測—重疊票改互斥修正版"
    parent_strategy_id = "legacy_biglotto__predict_biglotto_elite7__eb46a9856446"
    parent_adapter_type = BigLottoEliteSevenAdapter
    native_ticket_count = 7


DISJOINT_REPAIR_ADAPTER_TYPES: tuple[type[_BigLottoDisjointRepairAdapter], ...] = (
    BigLottoHighPrizeTrendDisjointRepairAdapter,
    BigLottoZoneBalanceFiveDisjointRepairAdapter,
    BigLottoEchoPhase2DisjointRepairAdapter,
    BigLottoAprioriDisjointRepairAdapter,
    BigLottoTestPceDisjointRepairAdapter,
    BigLottoSevenBetClusterDisjointRepairAdapter,
    BigLottoSocialWisdomDisjointRepairAdapter,
    BigLottoEliteSevenDisjointRepairAdapter,
)

__all__ = [
    "DISJOINT_REPAIR_ADAPTER_TYPES",
    "BigLottoAprioriDisjointRepairAdapter",
    "BigLottoEchoPhase2DisjointRepairAdapter",
    "BigLottoEliteSevenDisjointRepairAdapter",
    "BigLottoHighPrizeTrendDisjointRepairAdapter",
    "BigLottoSevenBetClusterDisjointRepairAdapter",
    "BigLottoSocialWisdomDisjointRepairAdapter",
    "BigLottoTestPceDisjointRepairAdapter",
    "BigLottoZoneBalanceFiveDisjointRepairAdapter",
    "repair_tickets_disjoint",
]
