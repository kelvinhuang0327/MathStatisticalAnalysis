"""Assertions for strategy catalog identity registration."""

from lottolab.domain.strategies import StrategyDescriptor
from lottolab.strategies.catalog import StrategyCatalog


def registered_descriptor(catalog: StrategyCatalog, strategy_id: str) -> StrategyDescriptor:
    matches = tuple(item for item in catalog if item.strategy_id == strategy_id)
    assert len(matches) == 1, f"{strategy_id} must be registered exactly once; found {len(matches)}"
    return matches[0]
