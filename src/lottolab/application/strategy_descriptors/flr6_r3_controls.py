"""Fixed same-cost R3 controls for the four FLR6 ticket counts."""

from __future__ import annotations

from typing import ClassVar, cast

from lottolab.application.fixed_layout_flr6_r3_control_registration import (
    FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS,
)
from lottolab.application.strategy_descriptors import StrategyDescriptor
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow, PortfolioBetAdapter


class _FrozenFlr6R3ControlAdapter(PortfolioBetAdapter):
    """Emit one copied R3 control portfolio without consulting replay history."""

    min_history = 0
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    tickets: ClassVar[tuple[tuple[int, ...], ...]] = ()

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        del history, lottery_type
        return self.tickets


class _Flr6R3ControlK25(_FrozenFlr6R3ControlAdapter):
    strategy_id = FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS[0].strategy_id
    strategy_name = FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS[0].strategy_name
    strategy_version = FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS[0].strategy_version
    native_ticket_count = 25
    tickets = cast(tuple[tuple[int, ...], ...], FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS[0].tickets)


class _Flr6R3ControlK35(_FrozenFlr6R3ControlAdapter):
    strategy_id = FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS[1].strategy_id
    strategy_name = FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS[1].strategy_name
    strategy_version = FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS[1].strategy_version
    native_ticket_count = 35
    tickets = cast(tuple[tuple[int, ...], ...], FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS[1].tickets)


class _Flr6R3ControlK40(_FrozenFlr6R3ControlAdapter):
    strategy_id = FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS[2].strategy_id
    strategy_name = FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS[2].strategy_name
    strategy_version = FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS[2].strategy_version
    native_ticket_count = 40
    tickets = cast(tuple[tuple[int, ...], ...], FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS[2].tickets)


class _Flr6R3ControlK54(_FrozenFlr6R3ControlAdapter):
    strategy_id = FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS[3].strategy_id
    strategy_name = FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS[3].strategy_name
    strategy_version = FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS[3].strategy_version
    native_ticket_count = 54
    tickets = cast(tuple[tuple[int, ...], ...], FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS[3].tickets)


_ADAPTERS: tuple[type[PortfolioBetAdapter], ...] = (
    _Flr6R3ControlK25,
    _Flr6R3ControlK35,
    _Flr6R3ControlK40,
    _Flr6R3ControlK54,
)

DESCRIPTORS = tuple(
    StrategyDescriptor(
        strategy_id=spec.strategy_id,
        lottery_type=spec.lottery_type,
        display_name=spec.strategy_name,
        version=spec.strategy_version,
        ticket_count=spec.ticket_count,
        replay_entry=adapter,
        fingerprint_algorithm="fixed_reference",
    )
    for spec, adapter in zip(FIXED_LAYOUT_FLR6_R3_CONTROL_SPECS, _ADAPTERS, strict=True)
)
