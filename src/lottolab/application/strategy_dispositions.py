"""One disposition for every Big Lotto catalog strategy (plan task N10).

The full strategy catalog holds 221 strategies: 135 backtested, 74 closed as
unexecutable and 12 duplicate aliases of another strategy. This module gives
every row exactly one disposition:

* ``KEEP``: backtested; it stays in the ranking. A kept strategy whose
  empirical-Bayes shrunk predictive gain is zero carries a zero-gain note in
  the ranking (its win rate is fully explained by layout and luck).
* ``CLOSED_UNEXECUTABLE``: cannot be run; it never enters the ranking.
* ``MERGED_INTO_TARGET``: the same strategy under another name; it is merged
  into its target (chains are followed to the final target) and never ranked
  on its own, so the ranking lists each strategy once.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from typing import Final

from lottolab.domain.biglotto_full_strategy_catalog import (
    FullStrategyCatalog,
    ReproductionStatus,
    load_full_strategy_catalog,
)

ZERO_GAIN_TOLERANCE: Final = 1e-12
ZERO_GAIN_NOTE: Final = "預測增益收縮後為 0:中獎率可由排法與運氣解釋"


class Disposition(StrEnum):
    KEEP = "KEEP"
    CLOSED_UNEXECUTABLE = "CLOSED_UNEXECUTABLE"
    MERGED_INTO_TARGET = "MERGED_INTO_TARGET"


@dataclass(frozen=True, slots=True)
class StrategyDisposition:
    strategy_id: str
    strategy_version: str
    disposition: Disposition
    merged_into: str | None
    reason: str


_BY_STATUS: Final = {
    ReproductionStatus.BACKTESTED: Disposition.KEEP,
    ReproductionStatus.CLOSED_UNEXECUTABLE: Disposition.CLOSED_UNEXECUTABLE,
    ReproductionStatus.DUPLICATE_ALIAS: Disposition.MERGED_INTO_TARGET,
}


def resolve_alias_targets(direct: Mapping[str, str]) -> dict[str, str]:
    """Follow alias chains to the final target; refuse cycles."""
    resolved: dict[str, str] = {}
    for alias in direct:
        seen = {alias}
        target = direct[alias]
        while target in direct:
            if target in seen:
                raise ValueError(f"alias cycle through {target}")
            seen.add(target)
            target = direct[target]
        resolved[alias] = target
    return resolved


def catalog_dispositions(
    catalog: FullStrategyCatalog | None = None,
) -> tuple[StrategyDisposition, ...]:
    """Every catalog row with its disposition, in catalog order."""
    catalog = catalog or load_full_strategy_catalog()
    direct = {
        record.strategy_id: record.duplicate_alias_target
        for record in catalog.records
        if record.duplicate_alias_target is not None
    }
    targets = resolve_alias_targets(direct)
    rows: list[StrategyDisposition] = []
    for record in catalog.records:
        disposition = _BY_STATUS.get(record.reproduction_status)
        if disposition is None:
            raise ValueError(
                f"{record.strategy_id} has no disposition for {record.reproduction_status}"
            )
        reason = (
            record.why_not_runnable
            if disposition is Disposition.CLOSED_UNEXECUTABLE
            else record.status_reason
        )
        rows.append(
            StrategyDisposition(
                strategy_id=record.strategy_id,
                strategy_version=record.strategy_version,
                disposition=disposition,
                merged_into=targets.get(record.strategy_id),
                reason=reason,
            )
        )
    return tuple(rows)


@cache
def big_lotto_alias_targets() -> Mapping[str, str]:
    """Alias strategy id -> final target id, from the packaged catalog."""
    return {
        row.strategy_id: row.merged_into
        for row in catalog_dispositions()
        if row.merged_into is not None
    }


def alias_targets(lottery_type: str) -> Mapping[str, str]:
    return big_lotto_alias_targets() if lottery_type == "BIG_LOTTO" else {}


def is_zero_predictive_gain(shrunk_gain: float | None) -> bool:
    return shrunk_gain is not None and abs(shrunk_gain) <= ZERO_GAIN_TOLERANCE
