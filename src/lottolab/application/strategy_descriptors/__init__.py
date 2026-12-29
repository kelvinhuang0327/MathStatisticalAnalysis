"""Discovery and validation of native replay strategy descriptors.

Each module in this package supplies DESCRIPTORS.  Descriptors use existing
strategy implementations, so adding a family member needs no inventory or API
registration.  Legacy bindings remain in the native inventory during migration.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from importlib import import_module
from pathlib import Path
from pkgutil import iter_modules
from typing import Literal

from lottolab.application.historical_replay_adapters import NativeReplayStrategyImplementation
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior
from lottolab.strategies.adapters.base import PortfolioBetAdapter


@dataclass(frozen=True, slots=True)
class StrategyDescriptor:
    strategy_id: str
    lottery_type: LotteryType
    display_name: str
    version: str
    ticket_count: int
    replay_entry: type[PortfolioBetAdapter]
    fingerprint_algorithm: Literal[
        "renewal_hazard",
        "conditional_te",
        "weighted_subset",
        "disjoint_repair",
        "marginal_coverage",
        "marginal_coverage_wide",
        "k5_borda_interleaved",
        "k5_borda_tail_single_replacement",
        "bhy1",
        "ehg4",
        "k5_switch_r9",
        "fixed_reference",
        "spr3_source_parity",
    ]
    behavior: ReplayBehavior = ReplayBehavior.DETERMINISTIC
    source_file: str = ""
    source_module: str = ""

    def implementation(self) -> NativeReplayStrategyImplementation:
        implementation = self.replay_entry()
        actual = (
            implementation.strategy_id,
            getattr(implementation, "strategy_name", None),
            implementation.strategy_version,
            implementation.native_ticket_count,
        )
        expected = (self.strategy_id, self.display_name, self.version, self.ticket_count)
        if actual != expected:
            # A descriptor can give an existing family implementation a new identity.
            # Keep existing classes untouched so their public provenance is preserved.
            configured = type(
                f"Descriptor_{self.strategy_id}",
                (self.replay_entry,),
                {
                    "__module__": self.source_module,
                    "strategy_id": self.strategy_id,
                    "strategy_name": self.display_name,
                    "strategy_version": self.version,
                    "native_ticket_count": self.ticket_count,
                    "implementation_identity": f"{self.strategy_id}:{self.version}:DESCRIPTOR",
                },
            )
            implementation = configured()
        if self.lottery_type not in getattr(implementation, "supported_lottery_types", ()):
            raise ValueError(f"strategy descriptor has unsupported lottery: {self.strategy_id}")
        return implementation


def strategy_descriptors() -> tuple[StrategyDescriptor, ...]:
    """Discover packaged descriptors in a stable order, rejecting duplicate identities."""
    found: list[StrategyDescriptor] = []
    identities: set[tuple[LotteryType, str, str]] = set()
    for module in sorted(iter_modules(__path__), key=lambda item: item.name):
        if module.ispkg or module.name.startswith("_"):
            continue
        descriptor_module = import_module(f"{__name__}.{module.name}")
        for descriptor in descriptor_module.DESCRIPTORS:
            if not isinstance(descriptor, StrategyDescriptor):
                raise TypeError(f"invalid strategy descriptor in {module.name}")
            identity = (descriptor.lottery_type, descriptor.strategy_id, descriptor.version)
            if identity in identities:
                raise ValueError(f"duplicate strategy descriptor: {identity}")
            identities.add(identity)
            project_root = Path(__file__).resolve().parents[4]
            module_file = descriptor_module.__file__
            if module_file is None:
                raise ValueError(f"descriptor module has no source file: {module.name}")
            source_file = str(Path(module_file).resolve().relative_to(project_root))
            found.append(
                replace(
                    descriptor, source_file=source_file, source_module=descriptor_module.__name__
                )
            )
    return tuple(found)
