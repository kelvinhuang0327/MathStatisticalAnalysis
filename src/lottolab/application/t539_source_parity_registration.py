"""Register source-parity repairs without changing existing replay identities."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from lottolab.application.historical_replay_adapters import (
    ReplayStrategyBinding,
    binding_from_implementation,
)
from lottolab.application.other_lottery_layout_replay import (
    T539_LAYOUT_SOURCES,
    T539LayoutImplementation,
)
from lottolab.domain.historical_replay import ReplayBehavior
from lottolab.strategies.adapters.daily539_source_parity_extra import source_parity_extra_adapters
from lottolab.strategies.adapters.daily539_source_parity_last import source_parity_last_adapters
from lottolab.strategies.adapters.daily539_source_parity_zone import (
    Daily539SourceParityAutoAdapter,
    Daily539SourceParityZoneAdapter,
)


def t539_source_parity_bindings() -> tuple[ReplayStrategyBinding, ...]:
    return tuple(
        binding_from_implementation(implementation, behavior=ReplayBehavior.DETERMINISTIC)
        for implementation in (
            Daily539SourceParityZoneAdapter(),
            Daily539SourceParityAutoAdapter(),
            *source_parity_extra_adapters(),
            *source_parity_last_adapters(),
        )
    )


def t539_source_parity_layout_bindings() -> tuple[ReplayStrategyBinding, ...]:
    root = Path(__file__).resolve().parents[3]
    sources = {
        name: hashlib.sha256((root / name).read_bytes()).hexdigest()
        for name in T539_LAYOUT_SOURCES
    }
    bindings: list[ReplayStrategyBinding] = []
    for parent in t539_source_parity_bindings():
        strategy = parent.strategy
        implementation = T539LayoutImplementation(
            parent.implementation,
            parent_name=strategy.strategy_name,
            parent_version=strategy.strategy_version,
        )
        payload = {
            "contract": "T539_LAYOUT_VARIANT_FINGERPRINT_V1",
            "parent_strategy_id": strategy.strategy_id,
            "parent_strategy_version": strategy.strategy_version,
            "parent_fingerprint": strategy.fingerprint,
            "parent_module": type(parent.implementation).__module__,
            "native_ticket_count": strategy.native_ticket_count,
            "source_sha256": sources,
        }
        normalized = json.loads(json.dumps(payload))
        encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode("utf-8")
        fingerprint = hashlib.sha256(encoded).hexdigest()
        bindings.append(
            binding_from_implementation(
                implementation, behavior=ReplayBehavior.DETERMINISTIC, fingerprint=fingerprint
            )
        )
    return tuple(bindings)
