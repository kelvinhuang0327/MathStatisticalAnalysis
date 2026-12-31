"""Build the read-only, cross-source Replay strategy identity index."""

from __future__ import annotations

import ast
import hashlib
import importlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import cast

from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    Daily539ReplayAdapter,
    PowerLottoReplayAdapter,
    ReplayStrategyBinding,
    ReplayStrategyImplementation,
    binding_from_implementation,
    binding_from_p638_spec,
    t539_replay_bindings,
)
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.native_source_replay import NativeSourceReplay
from lottolab.application.powerlotto_source_fft_layout import (
    powerlotto_source_fft_layout_bindings,
)
from lottolab.application.selection_ledger_replay import (
    CAUSALITY_REJECTED,
    SelectionLedgerReplay,
)
from lottolab.application.spr4_power_layout import spr4_power_binding, spr4_power_layout_spec
from lottolab.application.use_cases.generate_bet import (
    instantiate_adapter,
    instantiate_portfolio_adapter,
)
from lottolab.domain.biglotto_full_strategy_catalog import (
    FullStrategyCatalog,
    ReproductionStatus,
    load_full_strategy_catalog,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior
from lottolab.domain.replay_strategy_inventory import (
    ReplayDataStatus,
    ReplayExecutionCapability,
    ReplayLifecycleStatus,
    ReplayStrategyAdapterMapping,
    ReplayStrategyBindingEvidence,
    ReplayStrategyIdentityMapping,
    ReplayStrategyInventory,
    ReplayStrategyInventoryItem,
    ReplayStrategySourceCount,
)
from lottolab.domain.strategies import ResponseShape, StrategyDescriptor
from lottolab.strategies.adapters.powerlotto_source_fft import (
    POWERLOTTO_WAVE1_AND_SOURCE_FFT,
)
from lottolab.strategies.adapters.powerlotto_spr4_source_parity import SPR4_SOURCE_STRATEGIES
from lottolab.strategies.adapters.powerlotto_warmup_successors import GSV2_POWER_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave2 import WAVE2_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave3 import WAVE3_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave4 import WAVE4_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave5 import WAVE5_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave6 import WAVE6_STRATEGIES
from lottolab.strategies.catalog import production_catalog
from lottolab.strategies.executable_registry import ExecutableRegistry

_PRODUCTION_CATALOG_LOCATOR = "src/lottolab/strategies/catalog.py"
_FULL_CATALOG_LOCATOR = "src/lottolab/strategies/data/biglotto_full_strategy_catalog_v1.json"
_FULL_CATALOG_EVIDENCE_LOCATOR = "src/lottolab/strategies/data"
_REPLAY_BATCH_LOCATOR = "src/lottolab/strategies/data/biglotto_replay_batch_exact2_evidence_v1.json"
_EXACT_NATIVE_LOCATOR = (
    "src/lottolab/strategies/data/biglotto_exact_native_k5_115000084_records_v1.json"
)
_LEGACY_SNAPSHOT_LOCATOR = "tests/fixtures/legacy/p600b/strategy_catalog.json"
_ADAPTER_ROOT = Path(__file__).resolve().parents[1] / "strategies" / "adapters"
_DATA_ROOT = Path(__file__).resolve().parents[1] / "strategies" / "data"
_REPOSITORY_ROOT = Path(__file__).resolve().parents[3]


@dataclass(slots=True)
class _MutableItem:
    lottery_type: LotteryType
    strategy_id: str
    display_name: str
    strategy_version: str | None
    source_kind: str
    source_locator: str
    lifecycle_status: ReplayLifecycleStatus
    replay_data_status: ReplayDataStatus
    execution_capability: ReplayExecutionCapability
    reconstruction_reason: str
    historical_data_count: int = 0
    historical_execution_count: int = 0
    native_ticket_count: int | None = None
    source_statuses: set[str] = field(default_factory=lambda: set())
    sources: dict[
        tuple[str, str, str, str | None, str, str | None], ReplayStrategyIdentityMapping
    ] = field(
        default_factory=lambda: cast(
            dict[
                tuple[str, str, str, str | None, str, str | None],
                ReplayStrategyIdentityMapping,
            ],
            {},
        )
    )
    adapter_mapping: ReplayStrategyAdapterMapping | None = None
    reconstructable: bool | None = None
    wrapper_callable: bool | None = None
    backfill_native_binding: bool | None = None
    execution_block_reason: str | None = None
    backfill_native_binding_sources: tuple[ReplayStrategyBindingEvidence, ...] = ()

    @property
    def identity(self) -> tuple[LotteryType, str, str | None]:
        return (self.lottery_type, self.strategy_id, self.strategy_version)

    def add_source(self, source: ReplayStrategyIdentityMapping) -> None:
        key = (
            source.source_kind,
            source.source_locator,
            source.strategy_id,
            source.strategy_version,
            source.mapping_kind,
            source.source_status,
        )
        self.sources[key] = source
        if source.source_status is not None:
            self.source_statuses.add(source.source_status)

    def freeze(self) -> ReplayStrategyInventoryItem:
        sources = tuple(self.sources[key] for key in sorted(self.sources))
        return ReplayStrategyInventoryItem(
            lottery_type=self.lottery_type,
            strategy_id=self.strategy_id,
            display_name=self.display_name,
            strategy_version=self.strategy_version,
            source_kind=self.source_kind,
            source_locator=self.source_locator,
            lifecycle_status=self.lifecycle_status,
            replay_data_status=self.replay_data_status,
            execution_capability=self.execution_capability,
            reconstruction_reason=self.reconstruction_reason,
            historical_data_count=self.historical_data_count,
            alias_or_identity_mapping=sources,
            adapter_mapping=self.adapter_mapping,
            source_statuses=tuple(sorted(self.source_statuses)),
            native_ticket_count=self.native_ticket_count,
            historical_execution_count=self.historical_execution_count,
            reconstructable=self.reconstructable,
            wrapper_callable=self.wrapper_callable,
            backfill_native_binding=self.backfill_native_binding,
            execution_block_reason=self.execution_block_reason,
            backfill_native_binding_sources=self.backfill_native_binding_sources,
        )


@dataclass(frozen=True, slots=True)
class _CodeIdentity:
    source_path: str
    class_name: str
    strategy_id: str
    strategy_name: str
    strategy_version: str
    supported_lottery_types: tuple[LotteryType, ...]
    source_status: str | None


_POWER_GRAPH_CODE_IDENTITY = _CodeIdentity(
    source_path="src/lottolab/strategies/adapters/powerlotto_graph_synergy.py",
    class_name="PowerLottoGraphSynergySeed42Adapter",
    strategy_id="power_graph_synergy_seed42_2bet",
    strategy_name="威力彩 Graph Synergy Louvain (固定種子42)",
    strategy_version="v0.1-seed42",
    supported_lottery_types=(LotteryType.POWER_LOTTO,),
    source_status="CODE_PRESENT",
)
_DIRECT_CODE_BINDING_IDENTITIES = frozenset(
    {
        (LotteryType.BIG_LOTTO, "research_biglotto__radical_recorded_causal_successor_v1", "v1"),
        (LotteryType.BIG_LOTTO, "research_biglotto__quick_ml_corrected_successor_v1", "v1"),
        (LotteryType.BIG_LOTTO, "research_biglotto__quick_ml_pattern_bounds_v1", "v0.1-research"),
        (
            LotteryType.BIG_LOTTO,
            "research_biglotto__k3_nonoverlap_optimizer_candidate_20261116",
            "v1.0.0",
        ),
        (
            LotteryType.BIG_LOTTO,
            "research_biglotto__k3_nonoverlap_ecp_candidate_20261116",
            "v1.0.0",
        ),
        (
            LotteryType.BIG_LOTTO,
            "research_k5_switch_r9_orthogonal_quick_251",
            "K5_SWITCH_R9_251_PRIOR_OUTCOMES_V1",
        ),
    }
)


@dataclass(frozen=True, slots=True)
class _HistoricalEvidence:
    execution_count: int
    locator: str


def _source_mapping(
    *,
    kind: str,
    locator: str,
    strategy_id: str,
    version: str | None,
    mapping: str,
    status: str | None = None,
) -> ReplayStrategyIdentityMapping:
    return ReplayStrategyIdentityMapping(
        source_kind=kind,
        source_locator=locator,
        strategy_id=strategy_id,
        strategy_version=version,
        mapping_kind=mapping,
        source_status=status,
    )


def _identity_key(
    lottery_type: LotteryType, strategy_id: str, version: str | None
) -> tuple[LotteryType, str, str | None]:
    return (lottery_type, strategy_id, version)


def _add_item(
    items: dict[tuple[LotteryType, str, str | None], _MutableItem],
    *,
    lottery_type: LotteryType,
    strategy_id: str,
    display_name: str,
    strategy_version: str | None,
    source_kind: str,
    source_locator: str,
    lifecycle_status: ReplayLifecycleStatus,
    replay_data_status: ReplayDataStatus,
    execution_capability: ReplayExecutionCapability,
    reconstruction_reason: str,
    source: ReplayStrategyIdentityMapping,
    adapter_mapping: ReplayStrategyAdapterMapping | None = None,
    source_statuses: tuple[str, ...] = (),
    native_ticket_count: int | None = None,
) -> _MutableItem:
    key = _identity_key(lottery_type, strategy_id, strategy_version)
    item = items.get(key)
    if item is None:
        item = _MutableItem(
            lottery_type=lottery_type,
            strategy_id=strategy_id,
            display_name=display_name,
            strategy_version=strategy_version,
            source_kind=source_kind,
            source_locator=source_locator,
            lifecycle_status=lifecycle_status,
            replay_data_status=replay_data_status,
            execution_capability=execution_capability,
            reconstruction_reason=reconstruction_reason,
            adapter_mapping=adapter_mapping,
        )
        items[key] = item
    elif item.display_name == item.strategy_id and display_name != strategy_id:
        item.display_name = display_name
    if adapter_mapping is not None:
        if item.adapter_mapping is None:
            item.adapter_mapping = adapter_mapping
            item.execution_capability = ReplayExecutionCapability.EXECUTABLE
        elif item.adapter_mapping.strategy_id != strategy_id or (
            item.adapter_mapping.strategy_version != strategy_version
        ):
            raise ValueError("adapter identity conflicts with the canonical strategy version")
    if native_ticket_count is not None:
        if type(native_ticket_count) is not int or native_ticket_count < 1:
            raise ValueError("native_ticket_count must be a positive integer")
        if item.native_ticket_count not in (None, native_ticket_count):
            raise ValueError("native ticket count conflicts with the canonical strategy identity")
        item.native_ticket_count = native_ticket_count
    item.add_source(source)
    item.source_statuses.update(source_statuses)
    return item


def _descriptor_fingerprint(descriptor: StrategyDescriptor) -> str:
    payload = {
        "provenance": descriptor.provenance,
        "strategy_id": descriptor.strategy_id,
        "version": descriptor.version,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()


def _production_binding(
    descriptor: StrategyDescriptor,
    registry: ExecutableRegistry,
    lottery_type: LotteryType,
) -> tuple[ReplayStrategyBinding | None, str | None]:
    """Resolve and type-check the catalog adapter through a Replay wrapper."""

    try:
        if lottery_type not in descriptor.lottery_types:
            raise ValueError(f"strategy does not support {lottery_type.value}")
        if not descriptor.executable:
            raise ValueError("catalog marks strategy as not executable")
        if lottery_type is LotteryType.POWER_LOTTO and descriptor.strategy_id not in {
            spec.strategy_id
            for spec in (
                *POWERLOTTO_WAVE1_AND_SOURCE_FFT,
                *WAVE2_STRATEGIES,
                *WAVE3_STRATEGIES,
                *WAVE4_STRATEGIES,
                *WAVE5_STRATEGIES,
                *WAVE6_STRATEGIES,
                *GSV2_POWER_STRATEGIES,
            )
        }:
            raise ValueError("no complete native second-zone replay source")
        adapter_class = registry.load_adapter(descriptor.strategy_id)
        implementation = (
            instantiate_adapter(descriptor.strategy_id, adapter_class)
            if descriptor.response_shape is ResponseShape.SINGLE_TICKET
            else instantiate_portfolio_adapter(descriptor.strategy_id, adapter_class)
        )
        actual_identity = (
            getattr(implementation, "strategy_id", None),
            getattr(implementation, "strategy_name", None),
            getattr(implementation, "strategy_version", None),
        )
        expected_identity = (
            descriptor.strategy_id,
            descriptor.strategy_name,
            descriptor.version,
        )
        if actual_identity != expected_identity:
            raise ValueError(f"adapter identity mismatch: expected {expected_identity!r}")
        supported_methods = (
            (
                "get_replay_tickets",
                "get_bets_with_emission",
                "get_bets",
                "get_one_bet_with_emission",
                "get_one_bet",
            )
            if lottery_type is not LotteryType.POWER_LOTTO
            else ("get_bets_with_emission", "get_one_bet_with_emission", "get_one_bet")
        )
        if not any(callable(getattr(implementation, name, None)) for name in supported_methods):
            raise TypeError("adapter has no ticket method accepted by its Replay adapter")
        unseeded_live_rng = any(
            item == "randomness:PROCESS_GLOBAL_UNSEEDED_MATH_RANDOM_EQUIVALENT"
            for item in descriptor.provenance
        )
        binding = binding_from_implementation(
            cast(ReplayStrategyImplementation, implementation),
            behavior=(
                ReplayBehavior.LEGACY_NONDETERMINISTIC
                if unseeded_live_rng
                else ReplayBehavior.DETERMINISTIC
            ),
            fingerprint=_descriptor_fingerprint(descriptor),
        )
        if lottery_type is LotteryType.BIG_LOTTO:
            BigLottoReplayAdapter((binding,))
        elif lottery_type is LotteryType.DAILY_539:
            Daily539ReplayAdapter((binding,))
        elif lottery_type is LotteryType.POWER_LOTTO:
            PowerLottoReplayAdapter((binding,))
        else:  # pragma: no cover - LotteryType is a closed project enum.
            raise ValueError(f"unsupported lottery type {lottery_type.value}")
        # The engine binding is intentionally constructed with the version in
        # the production descriptor, never from lifecycle alone.
        if binding.strategy.strategy_version != descriptor.version:
            raise ValueError("Replay binding version does not match the catalog descriptor")
        return binding, None
    except Exception as exc:  # Keep the identity visible with an exact blocker.
        detail = str(exc).replace("\n", " ").strip() or "no detail"
        return None, f"{type(exc).__name__}: {detail[:240]}"


def _binding_mapping(
    binding: ReplayStrategyBinding, adapter_type: type[object], locator: str
) -> ReplayStrategyAdapterMapping:
    return ReplayStrategyAdapterMapping(
        replay_adapter=f"{adapter_type.__module__}.{adapter_type.__qualname__}",
        implementation_locator=locator,
        strategy_id=binding.strategy.strategy_id,
        strategy_version=binding.strategy.strategy_version,
    )


def _literal_string(class_node: ast.ClassDef, field_name: str) -> str | None:
    for statement in class_node.body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
            value = statement.value
        elif isinstance(statement, ast.AnnAssign):
            targets = [statement.target]
            value = statement.value
        else:
            continue
        if any(isinstance(target, ast.Name) and target.id == field_name for target in targets) and (
            isinstance(value, ast.Constant) and isinstance(value.value, str)
        ):
            return value.value
    return None


def _literal_lottery_types(class_node: ast.ClassDef) -> tuple[LotteryType, ...]:
    expression: ast.expr | None = None
    for statement in class_node.body:
        if isinstance(statement, ast.Assign):
            targets = statement.targets
            value = statement.value
        elif isinstance(statement, ast.AnnAssign):
            targets = [statement.target]
            value = statement.value
        else:
            continue
        if any(
            isinstance(target, ast.Name) and target.id == "supported_lottery_types"
            for target in targets
        ):
            expression = value
            break
    if not isinstance(expression, (ast.Tuple, ast.List)):
        return ()
    types: list[LotteryType] = []
    for element in expression.elts:
        if (
            isinstance(element, ast.Attribute)
            and isinstance(element.value, ast.Name)
            and element.value.id == "LotteryType"
        ):
            try:
                types.append(LotteryType(element.attr))
            except ValueError:
                continue
    return tuple(dict.fromkeys(types))


def _scan_adapter_code() -> tuple[tuple[_CodeIdentity, ...], int]:
    """Find code identities without importing or executing source modules."""

    identities: list[_CodeIdentity] = []
    class_row_count = 0
    for source_path in sorted(_ADAPTER_ROOT.rglob("*.py")):
        try:
            module = ast.parse(source_path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(module):
            if not isinstance(node, ast.ClassDef):
                continue
            strategy_id = _literal_string(node, "strategy_id")
            strategy_version = _literal_string(node, "strategy_version")
            if strategy_id is None or strategy_version is None:
                continue
            class_row_count += 1
            strategy_name = _literal_string(node, "strategy_name") or strategy_id
            source_status = _literal_string(node, "status")
            relative_path = source_path.relative_to(_REPOSITORY_ROOT).as_posix()
            identity = _CodeIdentity(
                source_path=relative_path,
                class_name=node.name,
                strategy_id=strategy_id,
                strategy_name=strategy_name,
                strategy_version=strategy_version,
                supported_lottery_types=_literal_lottery_types(node),
                source_status=source_status,
            )
            identities.append(identity)
    return tuple(
        sorted(
            identities,
            key=lambda item: (
                item.strategy_id,
                item.strategy_version,
                item.source_path,
                item.class_name,
            ),
        )
    ), class_row_count


def _successful_count(value: object) -> int | None:
    record = _as_json_object(value)
    if record is None:
        return None
    for key in ("successful_execution_count", "ok_execution_count"):
        count = record.get(key)
        if type(count) is int and count >= 0:
            return count
    for key in ("execution_status_counts", "replay_status_counts", "status_counts"):
        counts = _as_json_object(record.get(key))
        if counts is not None:
            successful = [
                count
                for status, count in counts.items()
                if status in {"OK", "COMPLETE", "SUCCESS", "SUCCESSFUL"}
                and type(count) is int
                and count >= 0
            ]
            if successful:
                return sum(successful)
    return None


def _walk_method_evidence(
    value: object,
    *,
    locator: str,
    counts: dict[str, _HistoricalEvidence],
) -> None:
    record = _as_json_object(value)
    if record is not None:
        method_id = record.get("legacy_method_id")
        execution_count = _successful_count(record)
        if isinstance(method_id, str) and execution_count is not None:
            current = counts.get(method_id)
            if current is None or execution_count > current.execution_count:
                counts[method_id] = _HistoricalEvidence(
                    execution_count,
                    f"{locator}#legacy_method_id={method_id}",
                )
        for child in record.values():
            _walk_method_evidence(child, locator=locator, counts=counts)
    elif isinstance(value, list):
        for child in cast(list[object], value):
            _walk_method_evidence(child, locator=locator, counts=counts)


def _as_json_object(value: object) -> dict[str, object] | None:
    """Narrow parsed JSON mappings to string-keyed objects at each boundary."""

    if not isinstance(value, dict):
        return None
    keys = cast(dict[object, object], value)
    if not all(isinstance(key, str) for key in keys):
        return None
    return cast(dict[str, object], value)


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _historical_evidence(
    full_catalog: FullStrategyCatalog,
) -> tuple[
    dict[str, _HistoricalEvidence],
    dict[tuple[str, str], _HistoricalEvidence],
    dict[tuple[str, str], _HistoricalEvidence],
    int,
    int,
    tuple[str, ...],
    dict[str, object] | None,
]:
    method_counts: dict[str, _HistoricalEvidence] = {}
    exact_batch_counts: dict[tuple[str, str], _HistoricalEvidence] = {}
    exact_native_counts: dict[tuple[str, str], _HistoricalEvidence] = {}
    loaded_artifacts = 0
    missing_artifacts = 0
    integrity_issues: list[str] = []
    for filename, expected_sha256, role in full_catalog.source_artifacts:
        artifact_path = _DATA_ROOT / filename
        if not artifact_path.is_file():
            missing_artifacts += 1
            integrity_issues.append(f"MISSING_MANIFEST_ARTIFACT:{filename}")
            continue
        payload_bytes = artifact_path.read_bytes()
        actual_sha256 = hashlib.sha256(payload_bytes).hexdigest()
        # Some catalog entries pin the canonical evidence content hash rather
        # than the physical JSON file hash. Verify both the declared value and
        # the canonical content; a copied embedded digest alone proves nothing.
        if actual_sha256 != expected_sha256:
            try:
                evidence = _as_json_object(
                    json.loads(payload_bytes, object_pairs_hook=_unique_json_object)
                )
            except (UnicodeDecodeError, ValueError):
                evidence = None
            if evidence is not None and evidence.get("evidence_sha256") == expected_sha256:
                canonical = json.dumps(
                    {key: value for key, value in evidence.items() if key != "evidence_sha256"},
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode("utf-8")
                actual_sha256 = hashlib.sha256(canonical).hexdigest()
        if actual_sha256 != expected_sha256:
            integrity_issues.append(f"SHA256_MISMATCH:{filename}")
            continue
        loaded_artifacts += 1
        if "CAUSAL_BACKTEST" not in role and "CAUSAL_BACKTEST" not in filename.upper():
            continue
        payload = json.loads(payload_bytes)
        _walk_method_evidence(
            payload,
            locator=f"{_FULL_CATALOG_EVIDENCE_LOCATOR}/{filename}",
            counts=method_counts,
        )
        if filename == Path(_REPLAY_BATCH_LOCATOR).name:
            rows = payload.get("strategies", ())
            if not isinstance(rows, list):
                continue
            for row_value in cast(list[object], rows):
                row = _as_json_object(row_value)
                if row is None:
                    continue
                strategy_id = row.get("catalog_strategy_id")
                strategy_version = row.get("strategy_version")
                execution_count = row.get("execution_count")
                if (
                    isinstance(strategy_id, str)
                    and isinstance(strategy_version, str)
                    and type(execution_count) is int
                ):
                    identity = (strategy_id, strategy_version)
                    current = exact_batch_counts.get(identity)
                    if current is None or execution_count > current.execution_count:
                        exact_batch_counts[identity] = _HistoricalEvidence(
                            execution_count,
                            f"{_REPLAY_BATCH_LOCATOR}#strategies[{strategy_id}]",
                        )

    exact_native_payload: dict[str, object] | None = None
    exact_native_path = _DATA_ROOT / Path(_EXACT_NATIVE_LOCATOR).name
    if exact_native_path.is_file():
        raw = exact_native_path.read_bytes()
        try:
            payload_value = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload_value = None
        payload_object = _as_json_object(payload_value)
        if payload_object is None:
            integrity_issues.append(f"INVALID_JSON:{_EXACT_NATIVE_LOCATOR}")
        else:
            projection_sha256 = payload_object.get("projection_sha256")
            canonical = json.dumps(
                {key: value for key, value in payload_object.items() if key != "projection_sha256"},
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
            if (
                not isinstance(projection_sha256, str)
                or hashlib.sha256(canonical).hexdigest() != projection_sha256
            ):
                integrity_issues.append(f"PROJECTION_SHA256_MISMATCH:{_EXACT_NATIVE_LOCATOR}")
            else:
                exact_native_payload = payload_object
        payload = exact_native_payload or {}
        rows = payload.get("records", ())
        grouped: dict[tuple[str, str], _HistoricalEvidence] = {}
        native_rows = cast(list[object], rows) if isinstance(rows, list) else []
        for row_value in native_rows:
            row = _as_json_object(row_value)
            if row is None:
                continue
            strategy_id = row.get("strategy_id")
            version = row.get("catalog_strategy_version") or row.get("strategy_version")
            status_counts = _as_json_object(row.get("replay_status_counts"))
            complete = status_counts.get("COMPLETE") if status_counts is not None else None
            if not isinstance(strategy_id, str) or type(complete) is not int or complete < 0:
                continue
            # The catalog version is the exact source identity when present;
            # rows with a null catalog version remain their own artifact version.
            key = (strategy_id, version if isinstance(version, str) else "")
            current = grouped.get(key)
            if current is None or complete > current.execution_count:
                grouped[key] = _HistoricalEvidence(
                    complete,
                    (
                        f"{_EXACT_NATIVE_LOCATOR}#strategy_id={strategy_id}"
                        f"&version={version or 'UNKNOWN'}"
                    ),
                )
        for key, evidence in grouped.items():
            current = exact_native_counts.get(key)
            if current is None or evidence.execution_count > current.execution_count:
                exact_native_counts[key] = evidence
    else:
        integrity_issues.append(f"MISSING_PACKAGED_ARTIFACT:{_EXACT_NATIVE_LOCATOR}")
    return (
        method_counts,
        exact_batch_counts,
        exact_native_counts,
        loaded_artifacts,
        missing_artifacts,
        tuple(integrity_issues),
        exact_native_payload,
    )


def _catalog_lineage(descriptor: StrategyDescriptor) -> tuple[str, ...]:
    return tuple(
        value.split(":", 1)[1]
        for value in descriptor.provenance
        if value.startswith("full_strategy_catalog_id:")
    )


def _load_legacy_snapshot() -> tuple[dict[tuple[str, str], str], int]:
    snapshot_path = _REPOSITORY_ROOT / _LEGACY_SNAPSHOT_LOCATOR
    if not snapshot_path.is_file():
        return {}, 0
    payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        return {}, 0
    result: dict[tuple[str, str], str] = {}
    snapshot_rows = cast(list[object], payload)
    for row_value in snapshot_rows:
        row = _as_json_object(row_value)
        if row is None:
            continue
        strategy_id = row.get("strategy_id")
        version = row.get("version")
        lifecycle = row.get("lifecycle_status")
        if isinstance(strategy_id, str) and isinstance(version, str) and isinstance(lifecycle, str):
            result[(strategy_id, version)] = lifecycle
    return result, len(snapshot_rows)


def _adapter_for_lottery(lottery_type: LotteryType) -> type[object]:
    if lottery_type is LotteryType.BIG_LOTTO:
        return BigLottoReplayAdapter
    if lottery_type is LotteryType.DAILY_539:
        return Daily539ReplayAdapter
    if lottery_type is LotteryType.POWER_LOTTO:
        return PowerLottoReplayAdapter
    raise ValueError(f"unsupported lottery type {lottery_type.value}")


def _primary_adapter_mapping(
    binding: ReplayStrategyBinding,
    lottery_type: LotteryType,
    implementation_locator: str,
) -> ReplayStrategyAdapterMapping:
    return _binding_mapping(binding, _adapter_for_lottery(lottery_type), implementation_locator)


def _add_production_items(
    items: dict[tuple[LotteryType, str, str | None], _MutableItem],
    descriptors: tuple[StrategyDescriptor, ...],
    registry: ExecutableRegistry,
    legacy_statuses: dict[tuple[str, str], str],
) -> dict[str, tuple[LotteryType, str]]:
    lineages: dict[str, tuple[LotteryType, str]] = {}
    for descriptor in descriptors:
        source_status = descriptor.lifecycle_status.value
        locator = f"{_PRODUCTION_CATALOG_LOCATOR}#strategy_id={descriptor.strategy_id}"
        for lottery_type in descriptor.lottery_types:
            binding, blocker = _production_binding(descriptor, registry, lottery_type)
            if binding is None:
                capability = ReplayExecutionCapability.UNAVAILABLE
                data_status = ReplayDataStatus.NO_HISTORY
                adapter_mapping = None
                reason = f"Production adapter did not resolve to a Replay binding: {blocker}"
            else:
                capability = ReplayExecutionCapability.EXECUTABLE
                data_status = ReplayDataStatus.REBUILDABLE
                adapter_mapping = _primary_adapter_mapping(
                    binding,
                    lottery_type,
                    descriptor.adapter_path or "missing adapter_path",
                )
                reason = (
                    "The catalog adapter resolved to an identity-matched ReplayStrategyBinding; "
                    "no retained per-draw prediction rows were found in the packaged sources."
                )
            item = _add_item(
                items,
                lottery_type=lottery_type,
                strategy_id=descriptor.strategy_id,
                display_name=descriptor.strategy_name,
                strategy_version=descriptor.version,
                source_kind="PRODUCTION_CATALOG",
                source_locator=locator,
                lifecycle_status=ReplayLifecycleStatus(source_status),
                replay_data_status=data_status,
                execution_capability=capability,
                reconstruction_reason=reason,
                source=_source_mapping(
                    kind="PRODUCTION_CATALOG",
                    locator=locator,
                    strategy_id=descriptor.strategy_id,
                    version=descriptor.version,
                    mapping="CANONICAL_PRODUCTION_IDENTITY",
                    status=source_status,
                ),
                adapter_mapping=adapter_mapping,
                source_statuses=(source_status,),
            )
            prior_lifecycle = legacy_statuses.get((descriptor.strategy_id, descriptor.version))
            if prior_lifecycle is not None:
                item.add_source(
                    _source_mapping(
                        kind="LEGACY_CATALOG_SNAPSHOT",
                        locator=f"{_LEGACY_SNAPSHOT_LOCATOR}#strategy_id={descriptor.strategy_id}",
                        strategy_id=descriptor.strategy_id,
                        version=descriptor.version,
                        mapping="EXACT_ID_AND_VERSION_SNAPSHOT",
                        status=prior_lifecycle,
                    )
                )

        for full_id in _catalog_lineage(descriptor):
            if len(descriptor.lottery_types) == 1:
                lineages[full_id] = (descriptor.lottery_types[0], descriptor.version)
    return lineages


def _add_full_catalog_items(
    items: dict[tuple[LotteryType, str, str | None], _MutableItem],
    full_catalog: FullStrategyCatalog,
    method_evidence: dict[str, _HistoricalEvidence],
    exact_batch_evidence: dict[tuple[str, str], _HistoricalEvidence],
    exact_native_evidence: dict[tuple[str, str], _HistoricalEvidence],
    production_lineages: dict[str, tuple[LotteryType, str]],
) -> None:
    for record in full_catalog.records:
        identity = (record.strategy_id, record.strategy_version)
        evidence = (
            method_evidence.get(record.legacy_method_id)
            or exact_batch_evidence.get(identity)
            or exact_native_evidence.get(identity)
        )
        historical_execution_count = 0 if evidence is None else evidence.execution_count
        if record.reproduction_status is ReproductionStatus.CLOSED_UNEXECUTABLE:
            lifecycle_status = ReplayLifecycleStatus.REJECTED
            data_status = ReplayDataStatus.REJECTED
            reason = f"CLOSED_UNEXECUTABLE: {record.status_reason}"
        elif record.reproduction_status is ReproductionStatus.DUPLICATE_ALIAS:
            lifecycle_status = ReplayLifecycleStatus.UNREGISTERED_IDENTIFIED
            data_status = ReplayDataStatus.NO_HISTORY
            reason = (
                f"DUPLICATE_ALIAS targets {record.duplicate_alias_target}; "
                "the alias identity is retained and is not an independent executable strategy."
            )
        elif evidence is not None:
            lifecycle_status = ReplayLifecycleStatus.UNREGISTERED_IDENTIFIED
            data_status = ReplayDataStatus.ARTIFACT_ONLY
            reason = (
                f"{record.reproduction_status.value}: checksum-pinned source evidence records "
                f"{historical_execution_count} completed historical executions, but the packaged "
                "source contains no retained per-draw prediction rows or exact-version Replay "
                "adapter."
            )
        else:
            lifecycle_status = ReplayLifecycleStatus.UNREGISTERED_IDENTIFIED
            data_status = ReplayDataStatus.NO_HISTORY
            reason = (
                f"{record.reproduction_status.value}: no per-draw Replay data or current "
                "exact-version "
                "Replay adapter was found for this research identity."
            )
        locator = f"{_FULL_CATALOG_LOCATOR}#strategy_id={record.strategy_id}"
        source_statuses = (
            record.reproduction_status.value,
            record.legacy_runnable_status,
            record.legacy_recommended_action,
            record.r2_safety_disposition,
        )
        item = _add_item(
            items,
            lottery_type=LotteryType.BIG_LOTTO,
            strategy_id=record.strategy_id,
            display_name=record.legacy_method_id,
            strategy_version=record.strategy_version,
            source_kind="B649_RESEARCH_CATALOG",
            source_locator=locator,
            lifecycle_status=lifecycle_status,
            replay_data_status=data_status,
            execution_capability=ReplayExecutionCapability.UNAVAILABLE,
            reconstruction_reason=reason,
            source=_source_mapping(
                kind="B649_RESEARCH_CATALOG",
                locator=locator,
                strategy_id=record.strategy_id,
                version=record.strategy_version,
                mapping=(
                    f"DUPLICATE_ALIAS_TARGET:{record.duplicate_alias_target}"
                    if record.duplicate_alias_target is not None
                    else "CANONICAL_RESEARCH_IDENTITY"
                ),
                status=record.reproduction_status.value,
            ),
            source_statuses=source_statuses,
        )
        item.add_source(
            _source_mapping(
                kind="B649_RESEARCH_SOURCE_CODE",
                locator=(f"{record.source_path}@{record.source_commit}#{record.source_blob_id}"),
                strategy_id=record.strategy_id,
                version=record.strategy_version,
                mapping=f"SOURCE_SHA256:{record.source_sha256}",
                status=record.source_scan_status,
            )
        )
        item.historical_execution_count = max(
            item.historical_execution_count, historical_execution_count
        )
        if evidence is not None:
            item.add_source(
                _source_mapping(
                    kind="B649_REPLAY_ARTIFACT_SUMMARY",
                    locator=evidence.locator,
                    strategy_id=record.strategy_id,
                    version=record.strategy_version,
                    mapping="EXACT_LEGACY_METHOD_ID_AND_VERSION",
                    status=record.reproduction_status.value,
                )
            )
        lineage = production_lineages.get(record.strategy_id)
        if lineage is not None and lineage[1] != record.strategy_version:
            production_locator = f"{_PRODUCTION_CATALOG_LOCATOR}#strategy_id={record.strategy_id}"
            item.add_source(
                _source_mapping(
                    kind="PRODUCTION_CATALOG",
                    locator=production_locator,
                    strategy_id=record.strategy_id,
                    version=lineage[1],
                    mapping="SAME_ID_DIFFERENT_VERSION_RETAINED_SEPARATELY",
                    status=ReplayLifecycleStatus.ONLINE.value,
                )
            )


def _add_replay_binding_item(
    items: dict[tuple[LotteryType, str, str | None], _MutableItem],
    *,
    lottery_type: LotteryType,
    binding: ReplayStrategyBinding,
    source_kind: str,
    source_locator: str,
    implementation_locator: str,
) -> None:
    strategy = binding.strategy
    adapter_mapping = _primary_adapter_mapping(binding, lottery_type, implementation_locator)
    locator = f"{source_locator}#strategy_id={strategy.strategy_id}"
    _add_item(
        items,
        lottery_type=lottery_type,
        strategy_id=strategy.strategy_id,
        display_name=strategy.strategy_name,
        strategy_version=strategy.strategy_version,
        source_kind=source_kind,
        source_locator=locator,
        lifecycle_status=ReplayLifecycleStatus.UNREGISTERED_IDENTIFIED,
        replay_data_status=ReplayDataStatus.RECONSTRUCTABLE,
        execution_capability=ReplayExecutionCapability.EXECUTABLE,
        reconstruction_reason=(
            "An existing target-native Replay adapter accepted this exact id/version binding; "
            "the source identity is not promoted into the production catalog."
        ),
        source=_source_mapping(
            kind=source_kind,
            locator=locator,
            strategy_id=strategy.strategy_id,
            version=strategy.strategy_version,
            mapping="EXACT_REPLAY_ADAPTER_BINDING",
            status="UNREGISTERED_REPLAY_ADAPTER",
        ),
        adapter_mapping=adapter_mapping,
        native_ticket_count=(
            strategy.native_ticket_count if lottery_type is LotteryType.BIG_LOTTO else None
        ),
        source_statuses=("UNREGISTERED_REPLAY_ADAPTER",),
    )


def _code_identity_lottery(
    identity: _CodeIdentity,
    items: dict[tuple[LotteryType, str, str | None], _MutableItem],
) -> LotteryType | None:
    candidates = {
        key[0]
        for key in items
        if key[1] == identity.strategy_id and key[2] == identity.strategy_version
    }
    if len(candidates) == 1:
        return next(iter(candidates))
    if identity.supported_lottery_types:
        if len(identity.supported_lottery_types) == 1:
            return identity.supported_lottery_types[0]
        return None
    return None


def _direct_code_binding(
    identity: _CodeIdentity,
) -> tuple[ReplayStrategyBinding | None, str | None]:
    module_path = identity.source_path.removeprefix("src/").removesuffix(".py").replace("/", ".")
    try:
        module = importlib.import_module(module_path)
        adapter_class = getattr(module, identity.class_name)
        implementation = adapter_class()
        if not any(
            callable(getattr(implementation, name, None))
            for name in (
                "get_replay_tickets",
                "get_bets_with_emission",
                "get_bets",
                "get_one_bet_with_emission",
                "get_one_bet",
            )
        ):
            raise TypeError("source class has no supported ticket method")
        binding = binding_from_implementation(
            cast(ReplayStrategyImplementation, implementation),
            behavior=ReplayBehavior.DETERMINISTIC,
        )
        if (
            binding.strategy.strategy_id != identity.strategy_id
            or binding.strategy.strategy_version != identity.strategy_version
        ):
            raise ValueError("direct source binding id/version mismatch")
        if len(identity.supported_lottery_types) != 1:
            raise ValueError("direct source binding requires one exact lottery type")
        lottery_type = identity.supported_lottery_types[0]
        if lottery_type is LotteryType.BIG_LOTTO:
            BigLottoReplayAdapter((binding,))
        elif lottery_type is LotteryType.DAILY_539:
            Daily539ReplayAdapter((binding,))
        elif lottery_type is LotteryType.POWER_LOTTO:
            PowerLottoReplayAdapter((binding,))
        else:  # pragma: no cover - LotteryType is a closed project enum.
            raise ValueError(f"unsupported lottery type {lottery_type.value}")
        return binding, None
    except Exception as exc:
        detail = str(exc).replace("\n", " ").strip() or "no detail"
        return None, f"{type(exc).__name__}: {detail[:240]}"


def _add_code_sources(
    items: dict[tuple[LotteryType, str, str | None], _MutableItem],
    code_identities: tuple[_CodeIdentity, ...],
) -> int:
    unresolved = 0
    for identity in code_identities:
        lottery_type = _code_identity_lottery(identity, items)
        if lottery_type is None:
            unresolved += 1
            continue
        locator = f"{identity.source_path}#{identity.class_name}"
        key = _identity_key(lottery_type, identity.strategy_id, identity.strategy_version)
        existing = items.get(key)
        status = identity.source_status or "CODE_PRESENT"
        direct_binding = None
        binding_error = None
        if (lottery_type, identity.strategy_id, identity.strategy_version) in (
            _DIRECT_CODE_BINDING_IDENTITIES
        ):
            direct_binding, binding_error = _direct_code_binding(identity)
        direct_native_ticket_count = (
            direct_binding.strategy.native_ticket_count
            if direct_binding is not None
            and lottery_type is LotteryType.BIG_LOTTO
            and identity.strategy_id == "research_k5_switch_r9_orthogonal_quick_251"
            else None
        )
        implementation_locator = (
            f"{identity.source_path.removesuffix('.py').replace('/', '.')}.{identity.class_name}"
        )
        if existing is not None:
            existing.add_source(
                _source_mapping(
                    kind="STRATEGY_ADAPTER_CODE",
                    locator=locator,
                    strategy_id=identity.strategy_id,
                    version=identity.strategy_version,
                    mapping="EXACT_LOTTERY_ID_AND_VERSION",
                    status=status,
                )
            )
            if direct_binding is not None and existing.adapter_mapping is None:
                existing.adapter_mapping = _primary_adapter_mapping(
                    direct_binding,
                    lottery_type,
                    implementation_locator,
                )
                existing.execution_capability = ReplayExecutionCapability.EXECUTABLE
                existing.replay_data_status = ReplayDataStatus.REBUILDABLE
                existing.reconstruction_reason = _direct_binding_reason(identity)
            if direct_native_ticket_count is not None:
                if existing.native_ticket_count not in (None, direct_native_ticket_count):
                    raise ValueError("native ticket count conflicts with the R9 identity")
                existing.native_ticket_count = direct_native_ticket_count
            continue

        data_status = (
            ReplayDataStatus.REBUILDABLE
            if direct_binding is not None
            else ReplayDataStatus.CODE_ONLY
        )
        capability = (
            ReplayExecutionCapability.EXECUTABLE
            if direct_binding is not None
            else ReplayExecutionCapability.UNAVAILABLE
        )
        mapping = (
            _primary_adapter_mapping(direct_binding, lottery_type, implementation_locator)
            if direct_binding is not None
            else None
        )
        lifecycle = ReplayLifecycleStatus.CODE_ONLY
        reason = (
            _direct_binding_reason(identity)
            if direct_binding is not None
            else "Source code has a stable id/version but no pinned production registry and "
            "Replay adapter identity. Code presence alone is not executable evidence."
        )
        if binding_error is not None:
            reason = f"{reason} Direct binding failed: {binding_error}"
        _add_item(
            items,
            lottery_type=lottery_type,
            strategy_id=identity.strategy_id,
            display_name=identity.strategy_name,
            strategy_version=identity.strategy_version,
            source_kind="CODE_ONLY",
            source_locator=locator,
            lifecycle_status=lifecycle,
            replay_data_status=data_status,
            execution_capability=capability,
            reconstruction_reason=reason,
            source=_source_mapping(
                kind="STRATEGY_ADAPTER_CODE",
                locator=locator,
                strategy_id=identity.strategy_id,
                version=identity.strategy_version,
                mapping="DIRECT_CODE_IDENTITY",
                status=status,
            ),
            adapter_mapping=mapping,
            source_statuses=(status,),
            native_ticket_count=direct_native_ticket_count,
        )
    return unresolved


def _direct_binding_reason(identity: _CodeIdentity) -> str:
    if identity.strategy_id == "research_k5_switch_r9_orthogonal_quick_251":
        return (
            "This identity is executable through the historical Replay Backfill adapter only. "
            "Live prediction is intentionally unsupported, and the identity is not registered "
            "in the production catalog."
        )
    if identity.strategy_id == "research_biglotto__quick_ml_corrected_successor_v1":
        return (
            "A deterministic Replay adapter wraps the checked-in successor implementation. "
            "The Backfill Engine still has no registered native binding for this identity."
        )
    if identity.strategy_id == "power_graph_synergy_seed42_2bet":
        return (
            "A deterministic Replay adapter wraps the checked-in Graph implementation, which "
            "currently supplies only its first zone. The Backfill Engine excludes it until a "
            "complete second-zone replay source is available."
        )
    return "An exact deterministic adapter was constructed from this pinned code identity."


def _add_first_batch_registry(
    items: dict[tuple[LotteryType, str, str | None], _MutableItem],
    full_catalog: FullStrategyCatalog,
) -> tuple[int, int]:
    source_identity_count = 0
    unresolved_identity_count = 0
    records_by_id = {record.strategy_id: record for record in full_catalog.records}
    mappings_by_id = {
        mapping.registry_strategy_id: mapping for mapping in full_catalog.first_batch_mappings
    }
    for strategy_id in full_catalog.first_batch_strategy_ids:
        source_identity_count += 1
        mapping = mappings_by_id[strategy_id]
        if mapping.catalog_strategy_id is not None:
            record = records_by_id.get(mapping.catalog_strategy_id)
            if record is not None:
                target = items.get(
                    _identity_key(
                        LotteryType.BIG_LOTTO, record.strategy_id, record.strategy_version
                    )
                )
                if target is None:
                    raise ValueError(
                        f"exact first-batch mapping target is absent: {record.strategy_id}"
                    )
                target.add_source(
                    _source_mapping(
                        kind="B649_REPLAY_BATCH_REGISTRY",
                        locator=(
                            f"{_FULL_CATALOG_LOCATOR}#first_batch.strategy_ids[{strategy_id}]"
                        ),
                        strategy_id=strategy_id,
                        version=record.strategy_version,
                        mapping="EXACT_SOURCE_SYMBOL_MATCH",
                        status=mapping.mapping_status.value,
                    )
                )
                target.source_statuses.add(mapping.mapping_status.value)
                continue
        unresolved_identity_count += 1
        locator = f"{_FULL_CATALOG_LOCATOR}#first_batch.strategy_ids[{strategy_id}]"
        _add_item(
            items,
            lottery_type=LotteryType.BIG_LOTTO,
            strategy_id=strategy_id,
            display_name=strategy_id,
            strategy_version=None,
            source_kind="B649_REPLAY_BATCH_REGISTRY",
            source_locator=locator,
            lifecycle_status=ReplayLifecycleStatus.UNREGISTERED_IDENTIFIED,
            replay_data_status=ReplayDataStatus.NO_HISTORY,
            execution_capability=ReplayExecutionCapability.UNAVAILABLE,
            reconstruction_reason=mapping.mapping_reason,
            source=_source_mapping(
                kind="B649_REPLAY_BATCH_REGISTRY",
                locator=locator,
                strategy_id=strategy_id,
                version=None,
                mapping=mapping.mapping_status.value,
                status=mapping.mapping_status.value,
            ),
            source_statuses=(mapping.mapping_status.value,),
        )
    return source_identity_count, unresolved_identity_count


def _add_exact_native_artifact(
    items: dict[tuple[LotteryType, str, str | None], _MutableItem],
    payload: dict[str, object] | None,
) -> tuple[int, int]:
    if payload is None:
        return 0, 0
    unique: dict[tuple[str, str | None], dict[str, object]] = {}
    records = payload.get("records")
    if not isinstance(records, list):
        return 0, 0
    record_rows = cast(list[object], records)
    for row_value in record_rows:
        row = _as_json_object(row_value)
        if row is None:
            continue
        strategy_id = row.get("strategy_id")
        version = row.get("catalog_strategy_version") or row.get("strategy_version")
        if not isinstance(strategy_id, str):
            continue
        identity = (strategy_id, version if isinstance(version, str) else None)
        previous = unique.get(identity)
        status_counts = _as_json_object(row.get("replay_status_counts"))
        complete = status_counts.get("COMPLETE", 0) if status_counts is not None else 0
        previous_status_counts = (
            _as_json_object(previous.get("replay_status_counts")) if previous is not None else None
        )
        previous_complete_value = (
            previous_status_counts.get("COMPLETE", 0) if previous_status_counts is not None else 0
        )
        previous_complete = previous_complete_value if type(previous_complete_value) is int else -1
        if previous is None or (type(complete) is int and complete > previous_complete):
            unique[identity] = row

    for (strategy_id, version), row in unique.items():
        version_text = version or "UNKNOWN"
        locator = f"{_EXACT_NATIVE_LOCATOR}#strategy_id={strategy_id}&version={version_text}"
        status_counts = _as_json_object(row.get("replay_status_counts"))
        complete = status_counts.get("COMPLETE", 0) if status_counts is not None else 0
        execution_count = complete if type(complete) is int else 0
        key = _identity_key(LotteryType.BIG_LOTTO, strategy_id, version)
        item = items.get(key)
        if item is None:
            item = _add_item(
                items,
                lottery_type=LotteryType.BIG_LOTTO,
                strategy_id=strategy_id,
                display_name=str(row.get("display_name") or strategy_id),
                strategy_version=version,
                source_kind="HISTORICAL_REPLAY_ARTIFACT",
                source_locator=locator,
                lifecycle_status=ReplayLifecycleStatus.ARTIFACT_ONLY,
                replay_data_status=ReplayDataStatus.ARTIFACT_ONLY,
                execution_capability=ReplayExecutionCapability.ARTIFACT_ONLY,
                reconstruction_reason=(
                    "The packaged artifact contains aggregate replay/ranking evidence, but no "
                    "retained per-draw prediction rows or exact-version producer adapter."
                ),
                source=_source_mapping(
                    kind="HISTORICAL_REPLAY_ARTIFACT",
                    locator=locator,
                    strategy_id=strategy_id,
                    version=version,
                    mapping="ARTIFACT_ID_AND_VERSION",
                    status="AGGREGATE_REPLAY_PROJECTION",
                ),
                source_statuses=("AGGREGATE_REPLAY_PROJECTION",),
            )
        else:
            item.add_source(
                _source_mapping(
                    kind="HISTORICAL_REPLAY_ARTIFACT",
                    locator=locator,
                    strategy_id=strategy_id,
                    version=version,
                    mapping="EXACT_LOTTERY_ID_AND_VERSION",
                    status="AGGREGATE_REPLAY_PROJECTION",
                )
            )
        item.historical_execution_count = max(item.historical_execution_count, execution_count)
        item.historical_data_count = 0
    return len(unique), len(record_rows)


def _add_legacy_snapshot_only_rows(
    items: dict[tuple[LotteryType, str, str | None], _MutableItem],
    legacy_statuses: dict[tuple[str, str], str],
) -> int:
    catalog = production_catalog()
    catalog_identities = {
        (descriptor.strategy_id, descriptor.version, lottery_type)
        for descriptor in catalog
        for lottery_type in descriptor.lottery_types
    }
    count = 0
    for (strategy_id, version), lifecycle in legacy_statuses.items():
        if any(
            item_id == strategy_id and item_version == version
            for item_id, item_version, _ in catalog_identities
        ):
            continue
        # This frozen snapshot contains only historical lifecycle metadata.
        # Its rows remain visible without promoting those states to production.
        count += 1
        locator = f"{_LEGACY_SNAPSHOT_LOCATOR}#strategy_id={strategy_id}"
        _add_item(
            items,
            lottery_type=LotteryType.BIG_LOTTO,
            strategy_id=strategy_id,
            display_name=strategy_id,
            strategy_version=version,
            source_kind="LEGACY_CATALOG_SNAPSHOT",
            source_locator=locator,
            lifecycle_status=ReplayLifecycleStatus(lifecycle),
            replay_data_status=ReplayDataStatus.NO_HISTORY,
            execution_capability=ReplayExecutionCapability.UNAVAILABLE,
            reconstruction_reason=(
                f"The frozen snapshot records lifecycle {lifecycle}, but no current production "
                "descriptor, retained replay rows, or Replay adapter mapping exists."
            ),
            source=_source_mapping(
                kind="LEGACY_CATALOG_SNAPSHOT",
                locator=locator,
                strategy_id=strategy_id,
                version=version,
                mapping="FROZEN_SNAPSHOT_IDENTITY",
                status=lifecycle,
            ),
            source_statuses=(lifecycle,),
        )
    return count


def _model_state_is_missing(item: _MutableItem) -> bool:
    reason = item.reconstruction_reason.casefold()
    return "model" in reason and any(
        marker in reason for marker in ("missing", "not found", "unavailable", "does not exist")
    )


def _apply_execution_capabilities(
    items: Iterable[_MutableItem],
    native_binding_evidence: tuple[ReplayStrategyBindingEvidence, ...],
) -> None:
    """Add exact, source-backed Backfill facts without changing Inventory status."""

    evidence_by_identity: dict[
        tuple[LotteryType, str, str], list[ReplayStrategyBindingEvidence]
    ] = {}
    evidence_by_lottery_and_id: dict[tuple[LotteryType, str], set[str]] = {}
    for evidence in native_binding_evidence:
        evidence_by_identity.setdefault(evidence.identity, []).append(evidence)
        evidence_by_lottery_and_id.setdefault(
            (evidence.lottery_type, evidence.strategy_id), set()
        ).add(evidence.strategy_version)

    for item in items:
        identity_complete = item.strategy_version is not None
        model_state_missing = _model_state_is_missing(item)
        item.reconstructable = (
            None
            if not identity_complete or model_state_missing
            else item.replay_data_status
            in (ReplayDataStatus.REBUILDABLE, ReplayDataStatus.HAS_HISTORY)
        )
        item.wrapper_callable = (
            None
            if not identity_complete or model_state_missing
            else item.adapter_mapping is not None
        )

        if item.strategy_version is None:
            item.backfill_native_binding = None
            item.execution_block_reason = "SOURCE_IDENTITY_UNKNOWN: strategy_version is missing"
            continue

        exact_identity = (item.lottery_type, item.strategy_id, item.strategy_version)
        exact_evidence = evidence_by_identity.get(exact_identity, [])
        if exact_evidence:
            item.backfill_native_binding = True
            item.backfill_native_binding_sources = tuple(
                sorted(
                    set(exact_evidence),
                    key=lambda source: (source.source_kind, source.source_locator),
                )
            )
        elif evidence_by_lottery_and_id.get((item.lottery_type, item.strategy_id), set()):
            item.backfill_native_binding = None
            item.execution_block_reason = (
                "NATIVE_BINDING_VERSION_MISMATCH: current evidence has another strategy_version"
            )
        elif model_state_missing:
            item.backfill_native_binding = None
            item.execution_block_reason = "MODEL_STATE_UNKNOWN: required model state is unavailable"
        else:
            item.backfill_native_binding = False

        if item.execution_block_reason is not None:
            continue
        if item.backfill_native_binding is False:
            if item.strategy_id == "research_biglotto__quick_ml_corrected_successor_v1":
                item.execution_block_reason = "NO_CURRENT_NATIVE_BINDING"
            elif item.strategy_id == "power_graph_synergy_seed42_2bet":
                item.execution_block_reason = "NO_COMPLETE_SECOND_ZONE_REPLAY_SOURCE"
            elif item.lifecycle_status is ReplayLifecycleStatus.REJECTED:
                item.execution_block_reason = "SOURCE_REJECTED"
            elif item.replay_data_status is ReplayDataStatus.ARTIFACT_ONLY:
                item.execution_block_reason = "NO_REPLAYABLE_PREDICTION_SOURCE"
            else:
                item.execution_block_reason = "NO_CURRENT_NATIVE_BINDING"
            continue
        if model_state_missing:
            item.execution_block_reason = "MODEL_STATE_UNKNOWN: required model state is unavailable"
        elif item.reconstructable is not True:
            item.execution_block_reason = "NO_RECONSTRUCTABLE_REPLAY_DATA"
        elif item.wrapper_callable is not True:
            item.execution_block_reason = "NO_CALLABLE_REPLAY_WRAPPER"
        else:
            item.execution_block_reason = None


def _block_causality_rejected(items: Iterable[_MutableItem]) -> None:
    for item in items:
        reason = CAUSALITY_REJECTED.get(item.strategy_id)
        if reason is not None:
            item.reconstruction_reason = reason
            item.execution_block_reason = reason


_IMPORTED_REPLAY_SOURCE_KIND = "REPLAY_BACKFILL_IMPORTED_RESULT"
_HISTORICAL_RESEARCH_SOURCE_KIND = "HISTORICAL_RESEARCH_ARTIFACT"
_EHG4_NATIVE_BASE_STRATEGY_IDS = frozenset(
    {
        "research_biglotto_eh03_k5_saved_portfolio_gate_v1",
        "research_biglotto_eh06_k5_event_kernel_gate_v1",
        "research_biglotto_eh07_k5_nvar_gate_v1",
        "research_biglotto_eh08_k5_h0_persistence_gate_v1",
        "research_biglotto_eh11_k5_saved_portfolio_gate_v1",
        "research_biglotto_eh12_k5_saved_portfolio_gate_v1",
        "research_biglotto_eh15_k5_changepoint_gate_v1",
    }
)
_EHG4_NATIVE_STRATEGY_IDS = _EHG4_NATIVE_BASE_STRATEGY_IDS | frozenset(
    f"{strategy_id}_layout" for strategy_id in _EHG4_NATIVE_BASE_STRATEGY_IDS
)


@dataclass(frozen=True, slots=True)
class _ImportedReplayIdentitySpec:
    lottery_type: LotteryType
    strategy_id: str
    display_name: str
    strategy_version: str
    source_locator: str
    reconstruction_reason: str
    source_status: str | None = None
    source_kind: str = _IMPORTED_REPLAY_SOURCE_KIND
    additional_source_statuses: tuple[str, ...] = ()
    native_ticket_count: int | None = None


_IMPORTED_HISTORY_ONLY_REASON = (
    "Historical coverage comes from the imported Replay Backfill run. "
    "No current native executable binding is registered."
)

_L8D1_REPLACED_VERSIONS = {
    (LotteryType.BIG_LOTTO, "b649_new_horizon_minimax_disagreement_r1", "v0.1"): "v0.2",
    (LotteryType.BIG_LOTTO, "legacy_biglotto__evolution_engine__3df019c31ce4", "v0.1"): "v0.5",
    (
        LotteryType.BIG_LOTTO,
        "legacy_biglotto__frontend_auto_optimize_strategy__a121d28125c6",
        "v0.1",
    ): "v0.2",
}

_L8D1_BIG_LOTTO_VISIBLE_RANGES = {
    "b649_new_horizon_minimax_disagreement_r1": ("96000001", "115000011"),
    "legacy_biglotto__evolution_engine__3df019c31ce4": ("102000056", "115000011"),
    "legacy_biglotto__frontend_auto_optimize_strategy__a121d28125c6": (
        "102000056",
        "115000011",
    ),
    "research_biglotto__k30_geom_random_lag100_residual_v1": ("109000045", "115000011"),
    "research_biglotto__k30_geometry_qchamp_historical_v1": ("109000045", "115000011"),
    "research_biglotto__radical_gap_complete_v1": ("96000051", "114000108"),
    "tasklocal_evolution_h1_duplicate_completion_20261105": ("109000045", "115000011"),
    "tasklocal_evolution_h2_uniform_cover_20261105": ("109000045", "115000011"),
}
_L8D1_POWER_LOTTO_VISIBLE_RANGES = {
    1903: ("97000031", "114000065"),
    1883: ("97000051", "114000065"),
    1833: ("98000003", "114000065"),
    1733: ("98000103", "114000065"),
    1182: ("97000032", "114000065"),
}


def _l8d1_display_name(lottery: str, strategy_id: str, version: str, periods: int) -> str:
    """Make legacy/research identity and limited historical scope obvious in the UI."""
    lottery_type = LotteryType(lottery)
    label = "研究版歷史回放" if strategy_id.startswith("research_") else "舊版歷史回放"
    replacement = _L8D1_REPLACED_VERSIONS.get((lottery_type, strategy_id, version))
    replacement_label = " replaced by " + replacement if replacement is not None else ""
    if lottery_type is LotteryType.BIG_LOTTO:
        visible_range = _L8D1_BIG_LOTTO_VISIBLE_RANGES[strategy_id]
    else:
        visible_range = _L8D1_POWER_LOTTO_VISIBLE_RANGES[periods]
    return (
        f"{strategy_id} {version} ({label}; period range "
        f"{visible_range[0]}-{visible_range[1]}{replacement_label})"
    )


_IMPORTED_REPLAY_IDENTITIES: tuple[_ImportedReplayIdentitySpec, ...] = (
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="legacy_biglotto__test_cluster_cover__5b43959e7c55",
        display_name="Cluster Cover v0.2 (歷史研究結果)",
        strategy_version="v0.2-research-frequency100",
        source_locator=(
            "research-store-saved-k3-projection-v1:cluster-cover-v0.2-research-frequency100"
        ),
        reconstruction_reason=(
            "Saved research-only variant; replay history is available only when an exact "
            "version is present in the selected Replay Backfill database. No current native "
            "executable binding is asserted."
        ),
        source_status="RESEARCH_STRATEGY",
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="research_biglotto__k9_optimal_coverage_candidate",
        display_name="大樂透 K9 最佳公平覆蓋候選研究策略",
        strategy_version="v0.1-research",
        source_locator=(
            "replay-backfill:d528aaecc35c4dae5e70a4330cfcd839d61345589f42fc6ac6fe06d9afb9c4a9"
        ),
        reconstruction_reason=_IMPORTED_HISTORY_ONLY_REASON,
        source_status="RESEARCH_STRATEGY",
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="research_biglotto__zone_momentum_complete_v1",
        display_name="Zone Momentum Complete",
        strategy_version="v1",
        source_locator=(
            "zone_successor_stage_642fb680b1a86e13c2594a6585b5c8f3776392936ff0681ac2b43f1846f73b5d"
        ),
        reconstruction_reason=(
            "Identified from imported Replay Backfill stage metadata; historical coverage "
            "comes strictly from Replay Backfill DB overlay with no current native executable "
            "binding."
        ),
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="evolution_h12_k30_geometry_completion",
        display_name="K30 Geometry (歷史研究策略)",
        strategy_version="v0.1",
        source_locator=(
            "src/lottolab/application/replay_strategy_inventory.py"
            "#evolution_h12_k30_geometry_completion"
        ),
        reconstruction_reason=(
            "Static K30 geometry research strategy identity; historical coverage comes strictly "
            "from Replay Backfill DB overlay with no current native executable binding."
        ),
        source_status="RESEARCH_STRATEGY",
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="evolution_h12_k30_matched_random_completion",
        display_name="K30 Matched Random (隨機補票對照組)",
        strategy_version="v0.1",
        source_locator=(
            "src/lottolab/application/replay_strategy_inventory.py"
            "#evolution_h12_k30_matched_random_completion"
        ),
        reconstruction_reason=(
            "Static K30 matched-random control baseline identity (non-production comparison "
            "reference only, not a future recommendation candidate); historical coverage comes "
            "strictly from Replay Backfill DB overlay with no current native executable binding."
        ),
        source_status="CONTROL_BASELINE",
    ),
    *(
        _ImportedReplayIdentitySpec(
            lottery_type=LotteryType.BIG_LOTTO,
            strategy_id=f"research_biglotto__submodular_sqrt_native_k{ticket_count}",
            display_name=f"K{ticket_count} Submodular Sqrt Native (歷史研究策略)",
            strategy_version="feature-sqrt-native-v1",
            source_locator=(
                "replay-backfill:988f6cc979a77e6f5227c0b0f7879fae98ab846de831b97b1e89947df9aa06bb"
            ),
            reconstruction_reason=_IMPORTED_HISTORY_ONLY_REASON,
            source_status="RESEARCH_STRATEGY",
        )
        for ticket_count in (6, 7, 8, 10, 11, 12, 25, 54)
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="research_biglotto__k5_cross_repaired_frozen_20261117_r1",
        display_name="K5 修正版 (現行補號)",
        strategy_version="v1.0.0",
        source_locator="replay-backfill:NUMBER2_A_K5_MATCHED_RANDOM_20261117_R1",
        reconstruction_reason=_IMPORTED_HISTORY_ONLY_REASON,
        source_status="RESEARCH_STRATEGY",
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="research_biglotto__k5_matched_random_frozen_20261117_r1",
        display_name="K5 修正版 (固定種子隨機基準)",
        strategy_version="v1.0.0",
        source_locator="replay-backfill:NUMBER2_A_K5_MATCHED_RANDOM_20261117_R1",
        reconstruction_reason=_IMPORTED_HISTORY_ONLY_REASON,
        source_status="CONTROL_BASELINE",
    ),
    *(
        _ImportedReplayIdentitySpec(
            lottery_type=LotteryType.BIG_LOTTO,
            strategy_id=f"research_biglotto__historical_random_k{ticket_count}_20261119_r1",
            display_name=f"K{ticket_count} 固定隨機歷史對照",
            strategy_version="v1.0.0",
            source_locator="replay-backfill:NUMBER2_B_BIGLOTTO_15K_RANDOM_CONTROL_50_20261119_R1",
            reconstruction_reason=(
                "Fixed-seed historical random control baseline, not a future recommendation; "
                "history is available only through its matching Replay Backfill run and no "
                "current native executable binding is registered."
            ),
            source_status="CONTROL_BASELINE",
        )
        for ticket_count in (1, 2, 3, 4, 5, 6, 7, 8, 10, 11, 12, 13, 25, 40, 54)
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="research_biglotto__k3_hedge_official_reference_20261117",
        display_name="K3 Hedge (歷史研究策略)",
        strategy_version="v1.0.0",
        source_locator=(
            "replay-backfill:4d9a74edeefa2d0953d47c9924b40c2d0a9f2d2f954ea9a48e17c60fb6c94fff"
        ),
        reconstruction_reason=_IMPORTED_HISTORY_ONLY_REASON,
        source_status="RESEARCH_STRATEGY",
    ),
    *(
        _ImportedReplayIdentitySpec(
            lottery_type=LotteryType.BIG_LOTTO,
            strategy_id=f"research_biglotto__k30_fixed_{pair_id}",
            display_name=f"K30 固定配對 {pair_id}",
            strategy_version="v1",
            source_locator=(
                "replay-backfill:3cdaab9ab5339e0b7433a68b6abf3103e268bd46fc089093e8a85dbee14c2c62"
            ),
            reconstruction_reason=_IMPORTED_HISTORY_ONLY_REASON,
            source_status="RESEARCH_STRATEGY",
        )
        for pair_id in ("414665013", "414671103")
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="research_biglotto__k30_fixed_random_control_20261119_r1",
        display_name="K30 固定種子隨機控制組 (歷史對照)",
        strategy_version="v1.0.0",
        source_locator=(
            "replay-backfill:befd9d8ec70c7cfe7d606511c42c9a7312deee1063800743488ad92cdcbb5543"
        ),
        reconstruction_reason=(
            "One fixed-seed portfolio used as a historical control; historical coverage comes "
            "from Replay Backfill DB overlay. No current native executable binding is registered."
        ),
        source_status="CONTROL_BASELINE",
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="legacy_biglotto__test_ecp__c9d5ac6decdd",
        display_name="B04 ECP 13 號短池 (歷史研究)",
        strategy_version="v0.2",
        source_locator=(
            "replay-backfill:c48cfa9ae59ce7c31ab3d5bb01391121cdec52d68661b129f6927bc7a5ac52b4"
        ),
        reconstruction_reason=(
            "Exact staged historical identity; saved history is shown only after a matching "
            "Replay Backfill run is available. No native executable binding is registered."
        ),
        source_status="RESEARCH_STRATEGY",
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="research_biglotto__radical_gap_complete_v2",
        display_name="K2 Radical Gap Complete v2 (歷史研究)",
        strategy_version="v2",
        source_locator="replay-backfill:k2_v2_83_b09e62744ea77afa3b485ec5",
        reconstruction_reason=(
            "Exact staged historical identity; saved history is shown only after a matching "
            "Replay Backfill run is available. No native executable binding is registered."
        ),
        source_status="RESEARCH_STRATEGY",
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="legacy_biglotto__biglotto_3bet_optimizer__2835d6cb20c5",
        display_name="B05 3-Bet Optimizer 13 號短池 (歷史研究)",
        strategy_version="v0.2",
        source_locator=(
            "replay-backfill:f2375d0d5a823338d65c2f64d904702a2121de3017625ddf3794aa0062b14350"
        ),
        reconstruction_reason=(
            "Exact staged historical identity; saved history is shown only after a matching "
            "Replay Backfill run is available. No native executable binding is registered."
        ),
        source_status="RESEARCH_STRATEGY",
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="research_biglotto__k3_cross_expert_fair_cover_20261119",
        display_name="K3 跨專家公平覆蓋",
        strategy_version="v1.0.0",
        source_locator=(
            "replay-backfill:bbcec3d72f8f1d7d9d124139f845a97e6ad6ea760d1b13fc9a9c6c0a71f8c82e"
        ),
        reconstruction_reason=_IMPORTED_HISTORY_ONLY_REASON,
        source_status="RESEARCH_STRATEGY",
    ),
    *(
        _ImportedReplayIdentitySpec(
            lottery_type=LotteryType.BIG_LOTTO,
            strategy_id=f"research_biglotto__prize_event_coverage_greedy_native_k{ticket_count}",
            display_name=f"K{ticket_count} 獎項事件貪婪覆蓋",
            strategy_version="prize-event-coverage-greedy-v1",
            source_locator=(
                "replay-backfill:91c7bad397d5dfbc20fccca42ae54bd6b8e398d6503273a855858b376ca78f16"
            ),
            reconstruction_reason=_IMPORTED_HISTORY_ONLY_REASON,
            source_status="RESEARCH_STRATEGY",
        )
        for ticket_count in (6, 7)
    ),
    *(
        _ImportedReplayIdentitySpec(
            lottery_type=LotteryType.POWER_LOTTO,
            strategy_id=f"research_powerlotto__historical_random_k{ticket_count}_20261119_r1",
            display_name=f"威力彩 K{ticket_count} 固定隨機控制",
            strategy_version="v1.0.0",
            source_locator=f"replay-backfill:{run_id}",
            reconstruction_reason=(
                "Fixed random control with a staged replay identity. "
                "The Replay Backfill store supplies historical coverage when available."
            ),
            source_status="CONTROL_BASELINE",
        )
        for ticket_count, run_id in (
            (1, "57aa0fe71cca7c6aa840d0423327aa799ebfc4dd266389274a26fd066d80a0c5"),
            (2, "51b2969442346a1821805dba35f02b4f959d4f8fc97d167e69445ca73d48b2b4"),
            (3, "b04551416d0c70c453f43b9c4c5caf84e15e3c28c48ca03f345213c696781dd2"),
            (4, "cb16f205477d79a13b9a0bbafe50dec30c4a8e2aea3c3d19d7285a7d12eca901"),
            (5, "368a10b154bdb557972c59fca65ea4cc6b8830951806c4b1fa2378c7e5de56b9"),
            (7, "69f95a62c28d8c9938197214526e7d91c5ccacf8924c76cef2fa005e33dabd4e"),
            (10, "0c59571af78ff53c50a061bf06faeb1435da36c9c7c486092e24120e169af1a4"),
            (11, "230077be87170ff97ce10dd233d12e96f1e2870780f949eea386ed41f3c9170d"),
            (12, "2614341c2b66bc1e4cb690752e38d4e82b770b920eb0d28101293c94ec401b44"),
            (25, "7928789e94bbac4aecc258b3bb2f6abbe6480c260d3cdc16d12caff16f54d814"),
        )
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="research_biglotto_eh03_k5_saved_portfolio_gate_v1",
        display_name="EH03 Recurrence State Gate K5（歷史研究）",  # noqa: RUF001
        strategy_version="v1.0.0",
        source_kind=_HISTORICAL_RESEARCH_SOURCE_KIND,
        source_locator=(
            "historical-research-artifact:NUMBER2_D_EH03_K5_RECURRENCE_REPLAY_20261125_R1"
        ),
        reconstruction_reason=(
            "Historical EH K5 identity served by a native Replay gate. The five-ticket "
            "portfolio can be rebuilt from strictly prior Big Lotto draws."
        ),
        source_status="RESEARCH_STRATEGY",
        additional_source_statuses=("UNVERIFIED",),
        native_ticket_count=5,
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="research_biglotto_eh12_k5_saved_portfolio_gate_v1",
        display_name="EH12 Wasserstein Window Shift K5（歷史研究）",  # noqa: RUF001
        strategy_version="v1.0.0",
        source_kind=_HISTORICAL_RESEARCH_SOURCE_KIND,
        source_locator=(
            "historical-research-artifact:NUMBER2_D_EH12_K5_WASSERSTEIN_REPLAY_20261125_R1"
        ),
        reconstruction_reason=(
            "Historical EH K5 identity served by a native Replay gate. The five-ticket "
            "portfolio can be rebuilt from strictly prior Big Lotto draws."
        ),
        source_status="RESEARCH_STRATEGY",
        additional_source_statuses=("UNVERIFIED",),
        native_ticket_count=5,
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="research_biglotto_eh06_k5_event_kernel_gate_v1",
        display_name="EH06 Event Kernel Gate K5（歷史研究）",  # noqa: RUF001
        strategy_version="v1.0.0",
        source_kind=_HISTORICAL_RESEARCH_SOURCE_KIND,
        source_locator=(
            "historical-research-artifact:NUMBER2_D_EH06_K5_EVENT_KERNEL_REPLAY_20261126_R1"
        ),
        reconstruction_reason=(
            "Historical EH K5 identity served by a native Replay gate. The five-ticket "
            "portfolio can be rebuilt from strictly prior Big Lotto draws."
        ),
        source_status="RESEARCH_STRATEGY",
        additional_source_statuses=("UNVERIFIED",),
        native_ticket_count=5,
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="research_biglotto_eh07_k5_nvar_gate_v1",
        display_name="EH07 NVAR Gate K5（歷史研究）",  # noqa: RUF001
        strategy_version="v1.0.0",
        source_kind=_HISTORICAL_RESEARCH_SOURCE_KIND,
        source_locator="historical-research-artifact:NUMBER2_D_EH07_K5_NVAR_REPLAY_20261126_R1",
        reconstruction_reason=(
            "Historical EH K5 identity served by a native Replay gate. The five-ticket "
            "portfolio can be rebuilt from strictly prior Big Lotto draws."
        ),
        source_status="RESEARCH_STRATEGY",
        additional_source_statuses=("UNVERIFIED",),
        native_ticket_count=5,
    ),
    _ImportedReplayIdentitySpec(
        lottery_type=LotteryType.BIG_LOTTO,
        strategy_id="research_biglotto_eh11_k5_saved_portfolio_gate_v1",
        display_name="EH11 MMD Gate K5（歷史研究）",  # noqa: RUF001
        strategy_version="v1.0.0",
        source_kind=_HISTORICAL_RESEARCH_SOURCE_KIND,
        source_locator="historical-research-artifact:NUMBER2_D_EH11_K5_MMD_REPLAY_20261126_R1",
        reconstruction_reason=(
            "Historical EH K5 identity served by a native Replay gate. The five-ticket "
            "portfolio can be rebuilt from strictly prior Big Lotto draws."
        ),
        source_status="RESEARCH_STRATEGY",
        additional_source_statuses=("UNVERIFIED",),
        native_ticket_count=5,
    ),


    *(
        _ImportedReplayIdentitySpec(
            lottery_type=(
                LotteryType.BIG_LOTTO if lottery == "BIG_LOTTO" else LotteryType.POWER_LOTTO
            ),
            strategy_id=strategy_id,
            display_name=_l8d1_display_name(lottery, strategy_id, version, periods),
            strategy_version=version,
            source_locator=(
                "data/databases/replay-backfill.sqlite3#"
                f"strategy_id={strategy_id};version={version}"
            ),
            reconstruction_reason=(
                "Exact historical Replay Backfill identity from saved formal history. "
                "Registered for history lookup only; no current native executable binding "
                "is asserted, and this identity cannot generate predictions."
            ),
            source_status=(
                "RESEARCH_STRATEGY" if strategy_id.startswith("research_") else "LEGACY_STRATEGY"
            ),
        )
        for lottery, strategy_id, version, periods in (
            ('BIG_LOTTO', 'b649_new_horizon_minimax_disagreement_r1', 'v0.1', 2166),
            ('BIG_LOTTO', 'legacy_biglotto__evolution_engine__3df019c31ce4', 'v0.1', 1500),
            (
                'BIG_LOTTO',
                'legacy_biglotto__frontend_auto_optimize_strategy__a121d28125c6',
                'v0.1',
                1500,
            ),
            ('BIG_LOTTO', 'research_biglotto__k30_geom_random_lag100_residual_v1', 'v1', 730),
            ('BIG_LOTTO', 'research_biglotto__k30_geometry_qchamp_historical_v1', 'v1', 730),
            ('BIG_LOTTO', 'research_biglotto__radical_gap_complete_v1', 'v1', 112),
            ('BIG_LOTTO', 'tasklocal_evolution_h1_duplicate_completion_20261105', 'h1-r1', 730),
            ('BIG_LOTTO', 'tasklocal_evolution_h2_uniform_cover_20261105', 'h2-r1', 730),
            ('POWER_LOTTO', 'power_biglotto_asm_3bet', 'v0.1-p638-wave5', 1903),
            ('POWER_LOTTO', 'power_biglotto_attention_replay_1bet', 'v0.1-p638-wave3', 1903),
            ('POWER_LOTTO', 'power_biglotto_auto_optimizer_alpha_25bet', 'v0.1-p638-wave4', 1903),
            ('POWER_LOTTO', 'power_biglotto_backtest_10bet', 'v0.1-p638-wave4', 1903),
            ('POWER_LOTTO', 'power_biglotto_cag_3bet', 'v0.1-p638-wave5', 1903),
            ('POWER_LOTTO', 'power_biglotto_cold_hunter_1bet', 'v0.1-p638-wave6', 1903),
            ('POWER_LOTTO', 'power_biglotto_core_satellite_12bet', 'v0.1-p638-wave4', 1903),
            ('POWER_LOTTO', 'power_biglotto_deviation_2bet', 'v0.1-p638-wave3', 1833),
            ('POWER_LOTTO', 'power_biglotto_diversified_ensemble_v6_3bet', 'v0.1-p638-wave5', 1903),
            ('POWER_LOTTO', 'power_biglotto_dm_dms_2bet', 'v0.1-p638-wave6', 1903),
            ('POWER_LOTTO', 'power_biglotto_dms_1bet', 'v0.1-p638-wave6', 1903),
            ('POWER_LOTTO', 'power_biglotto_dms_3bet', 'v0.1-p638-wave5', 1903),
            ('POWER_LOTTO', 'power_biglotto_dynamic_frequency_1bet', 'v0.1-p638-wave3', 1733),
            ('POWER_LOTTO', 'power_biglotto_echo_2bet', 'v0.1-p638-wave4', 1903),
            ('POWER_LOTTO', 'power_biglotto_elite_7bet', 'v0.1-p638-wave4', 1903),
            ('POWER_LOTTO', 'power_biglotto_enhanced_dual_2bet', 'v0.1-p638-wave5', 1833),
            ('POWER_LOTTO', 'power_biglotto_exhaustive_audit_3bet', 'v0.1-p638-wave5', 1883),
            ('POWER_LOTTO', 'power_biglotto_five_me_5bet', 'v0.1-p638-wave4', 1903),
            ('POWER_LOTTO', 'power_biglotto_gap_pressure_1bet', 'v0.1-p638-wave6', 1903),
            ('POWER_LOTTO', 'power_biglotto_gemini_phase2_7bet', 'v0.1-p638-wave3', 1833),
            ('POWER_LOTTO', 'power_biglotto_gemini_v1_2bet', 'v0.1-p638-wave4', 1883),
            ('POWER_LOTTO', 'power_biglotto_graph_predictor_1bet', 'v0.1-p638-wave3', 1903),
            ('POWER_LOTTO', 'power_biglotto_high_prize_trend_7bet', 'v0.1-p638-wave4', 1903),
            ('POWER_LOTTO', 'power_biglotto_hot_cooccurrence_1bet', 'v0.1-p638-wave3', 1903),
            ('POWER_LOTTO', 'power_biglotto_hpsb_1bet', 'v0.1-p638-wave5', 1903),
            ('POWER_LOTTO', 'power_biglotto_moderate_rank_1bet', 'v0.1-p638-wave6', 1903),
            ('POWER_LOTTO', 'power_biglotto_must_hit_top6_1bet', 'v0.1-p638-wave3', 1883),
            ('POWER_LOTTO', 'power_biglotto_mwsc_3bet', 'v0.1-p638-wave5', 1903),
            ('POWER_LOTTO', 'power_biglotto_optimized_ensemble_1bet', 'v0.1-p638-wave4', 1903),
            ('POWER_LOTTO', 'power_biglotto_p0_echo_2bet', 'v0.1-p638-wave3', 1903),
            ('POWER_LOTTO', 'power_biglotto_pure_cold_1bet', 'v0.1-p638-wave6', 1903),
            ('POWER_LOTTO', 'power_biglotto_random_core_satellite_3bet', 'v0.1-p638-wave5', 1903),
            ('POWER_LOTTO', 'power_biglotto_random_zone_split_3bet', 'v0.1-p638-wave5', 1903),
            ('POWER_LOTTO', 'power_biglotto_rebound_aware_1bet', 'v0.1-p638-wave6', 1903),
            ('POWER_LOTTO', 'power_biglotto_short_window_deviation_1bet', 'v0.1-p638-wave6', 1903),
            ('POWER_LOTTO', 'power_biglotto_smart_2bet', 'v0.1-p638-wave4', 1903),
            ('POWER_LOTTO', 'power_biglotto_tme_3bet', 'v0.1-p638-wave4', 1903),
            ('POWER_LOTTO', 'power_biglotto_tme_optimizer_4bet', 'v0.1-p638-wave4', 1903),
            ('POWER_LOTTO', 'power_biglotto_two_bet_elite_2bet', 'v0.1-p638-wave4', 1903),
            ('POWER_LOTTO', 'power_biglotto_two_bet_final_2bet', 'v0.1-p638-wave4', 1903),
            ('POWER_LOTTO', 'power_biglotto_two_bet_optimizer_2bet', 'v0.1-p638-wave4', 1903),
            ('POWER_LOTTO', 'power_biglotto_two_bet_optimizer_v2_2bet', 'v0.1-p638-wave4', 1903),
            ('POWER_LOTTO', 'power_biglotto_variant_history_11bet', 'v0.1-p638-wave4', 1903),
            ('POWER_LOTTO', 'power_biglotto_zdp_3bet', 'v0.1-p638-wave5', 1903),
            ('POWER_LOTTO', 'power_biglotto_zone_balance_5bet', 'v0.1-p638-wave3', 1903),
            ('POWER_LOTTO', 'power_biglotto_zone_momentum_1bet', 'v0.1-p638-wave6', 1182),
            ('POWER_LOTTO', 'power_biglotto_zone_split_3bet', 'v0.1-p638-wave4', 1903),
        )
    ),
)

_K30_MULTISEED_SOURCE_KIND = "REPLAY_BACKFILL_STAGE_CANDIDATE"
_K30_MULTISEED_IDENTITY_REASON = (
    "Exact K30 multi-seed identity recorded in a Replay Backfill Stage manifest. The Stage has "
    "not been imported into the formal Replay Backfill database, so this row does not claim "
    "formal history or a native executable/backfill binding."
)
_K30_MULTISEED_RUN_PARTITION_BY_STAGE: dict[str, tuple[str, str, int, int, int, int, bool, str]] = {
    "number2_k30_era_fullseed_0100_0124_20261123_r1": (
        "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
        "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        2138,
        2138,
        568,
        14200,
        True,
        "85a6349318e12674e07851daa960799da3075adc3965b39fb777492554024847",
    ),
}
_K30_MULTISEED_STAGE_SOURCE_ROWS: tuple[
    tuple[str, str, str, tuple[str, ...], str, str, str], ...
] = (
    # Exact identity, Stage, Run set, saved window, and raw provenance from the named manifests.
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0000",
        "v1",
        "number2_k30_era_multiseed_pilot_20261123_r1",
        ("629818f46794e03c901d3e957a9be4788cc78a49a35bf794a2047593101df340",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0001",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0002",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0003",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0004",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0005",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0006",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0007",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0008",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0009",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0010",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0011",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0012",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0013",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0014",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0015",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0016",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0017",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0018",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0019",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0020",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0021",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0022",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0023",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0024",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0025",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0026",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0027",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0028",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0029",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0030",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0031",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0032",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0033",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0034",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0035",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0036",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0037",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0038",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0039",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0040",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0041",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0042",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0043",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0044",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0045",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0046",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0047",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0048",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0049",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0050",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0051",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0052",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0053",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0054",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0055",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0056",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0057",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0058",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0059",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0060",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0061",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0062",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0063",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0064",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0065",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0066",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0067",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0068",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0069",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0070",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0071",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0072",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0073",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0074",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0075",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0076",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0077",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0078",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0079",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0080",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0081",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0082",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0083",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0084",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0085",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0086",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0087",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0088",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0089",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0090",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0091",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0092",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0093",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0094",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0095",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0096",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0097",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0098",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0099",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0100",
        "v1",
        "number2_k30_era_seed_0001_0100_20261123_r1",
        ("0caf814aade495c36b22fd0c9542545e053bd1966cc4d6abaa2882565d9b0878",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0101",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0102",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0103",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0104",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0105",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0106",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0107",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0108",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0109",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0110",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0111",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0112",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0113",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0114",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0115",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0116",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0117",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0118",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0119",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0120",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0121",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0122",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0123",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0124",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0125",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0126",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0127",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0128",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0129",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0130",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0131",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0132",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0133",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0134",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0135",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0136",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0137",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0138",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0139",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0140",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0141",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0142",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0143",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0144",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0145",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0146",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0147",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0148",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0149",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0150",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0151",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0152",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0153",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0154",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0155",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0156",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0157",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0158",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0159",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0160",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0161",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0162",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0163",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0164",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0165",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0166",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0167",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0168",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0169",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0170",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0171",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0172",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0173",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0174",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0175",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0176",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0177",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0178",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0179",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0180",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0181",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0182",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0183",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0184",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0185",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0186",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0187",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0188",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0189",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0190",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0191",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0192",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0193",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0194",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0195",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0196",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0197",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0198",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0199",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0200",
        "v1",
        "number2_k30_era_seed_0101_0200_20261123_r1",
        ("fed29fcdb481569a69813694c45b71bcaee3494331a3cf373a0f4d21e6eb6351",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0201",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0202",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0203",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0204",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0205",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0206",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0207",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0208",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0209",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0210",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0211",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0212",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0213",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0214",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0215",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0216",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0217",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0218",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0219",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0220",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0221",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0222",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0223",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0224",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0225",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0226",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0227",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0228",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0229",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0230",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0231",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0232",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0233",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0234",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0235",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0236",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0237",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0238",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0239",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0240",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0241",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0242",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0243",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0244",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0245",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0246",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0247",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0248",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0249",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0250",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0251",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0252",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0253",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0254",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0255",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0256",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0257",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0258",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0259",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0260",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0261",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0262",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0263",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0264",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0265",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0266",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0267",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0268",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0269",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0270",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0271",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0272",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0273",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0274",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0275",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0276",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0277",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0278",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0279",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0280",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0281",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0282",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0283",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0284",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0285",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0286",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0287",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0288",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0289",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0290",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0291",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0292",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0293",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0294",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0295",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0296",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0297",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0298",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0299",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0300",
        "v1",
        "number2_k30_era_seed_0201_0300_20261123_r1",
        ("d5b419ddd6ee9f2c3980b7208d848a8ff904e8241ef8a04dfc0e7526823b0fb3",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0301",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0302",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0303",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0304",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0305",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0306",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0307",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0308",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0309",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0310",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0311",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0312",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0313",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0314",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0315",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0316",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0317",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0318",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0319",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0320",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0321",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0322",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0323",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0324",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0325",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0326",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0327",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0328",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0329",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0330",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0331",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0332",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0333",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0334",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0335",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0336",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0337",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0338",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0339",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0340",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0341",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0342",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0343",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0344",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0345",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0346",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0347",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0348",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0349",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0350",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0351",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0352",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0353",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0354",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0355",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0356",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0357",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0358",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0359",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0360",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0361",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0362",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0363",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0364",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0365",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0366",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0367",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0368",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0369",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0370",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0371",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0372",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0373",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0374",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0375",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0376",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0377",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0378",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0379",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0380",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0381",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0382",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0383",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0384",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0385",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0386",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0387",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0388",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0389",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0390",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0391",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0392",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0393",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0394",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0395",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0396",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0397",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0398",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0399",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0400",
        "v1",
        "number2_k30_era_seed_0301_0400_20261123_r1",
        ("fa0214bfc4938661d0f4c3ae1dc2239a16ee21861de873b9ff0363d67f0acbc0",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0401",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0402",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0403",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0404",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0405",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0406",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0407",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0408",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0409",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0410",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0411",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0412",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0413",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0414",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0415",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0416",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0417",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0418",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0419",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0420",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0421",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0422",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0423",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0424",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0425",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0426",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0427",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0428",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0429",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0430",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0431",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0432",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0433",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0434",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0435",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0436",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0437",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0438",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0439",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0440",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0441",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0442",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0443",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0444",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0445",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0446",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0447",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0448",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0449",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0450",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0451",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0452",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0453",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0454",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0455",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0456",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0457",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0458",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0459",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0460",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0461",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0462",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0463",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0464",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0465",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0466",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0467",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0468",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0469",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0470",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0471",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0472",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0473",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0474",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0475",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0476",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0477",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0478",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0479",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0480",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0481",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0482",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0483",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0484",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0485",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0486",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0487",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0488",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0489",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0490",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0491",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0492",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0493",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0494",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0495",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0496",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0497",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0498",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0499",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0500",
        "v1",
        "number2_k30_era_seed_0401_0500_20261123_r1",
        ("78db7bcb95e448da7723189960790df9c13d46cb54570250784163697b9f1331",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0501",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0502",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0503",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0504",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0505",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0506",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0507",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0508",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0509",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0510",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0511",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0512",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0513",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0514",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0515",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0516",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0517",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0518",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0519",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0520",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0521",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0522",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0523",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0524",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0525",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0526",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0527",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0528",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0529",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0530",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0531",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0532",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0533",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0534",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0535",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0536",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0537",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0538",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0539",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0540",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0541",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0542",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0543",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0544",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0545",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0546",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0547",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0548",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0549",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0550",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0551",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0552",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0553",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0554",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0555",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0556",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0557",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0558",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0559",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0560",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0561",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0562",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0563",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0564",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0565",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0566",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0567",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0568",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0569",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0570",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0571",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0572",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0573",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0574",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0575",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0576",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0577",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0578",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0579",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0580",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0581",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0582",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0583",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0584",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0585",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0586",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0587",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0588",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0589",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0590",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0591",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0592",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0593",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0594",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0595",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0596",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0597",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0598",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0599",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0600",
        "v1",
        "number2_k30_era_seed_0501_0600_20261123_r1",
        ("8df998638bb6937dea08e0e5ec34a17b9b6578b62c0d61b65768062f187dc046",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0601",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0602",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0603",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0604",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0605",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0606",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0607",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0608",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0609",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0610",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0611",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0612",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0613",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0614",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0615",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0616",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0617",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0618",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0619",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0620",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0621",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0622",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0623",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0624",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0625",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0626",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0627",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0628",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0629",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0630",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0631",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0632",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0633",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0634",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0635",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0636",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0637",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0638",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0639",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0640",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0641",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0642",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0643",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0644",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0645",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0646",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0647",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0648",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0649",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0650",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0651",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0652",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0653",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0654",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0655",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0656",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0657",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0658",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0659",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0660",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0661",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0662",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0663",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0664",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0665",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0666",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0667",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0668",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0669",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0670",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0671",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0672",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0673",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0674",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0675",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0676",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0677",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0678",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0679",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0680",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0681",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0682",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0683",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0684",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0685",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0686",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0687",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0688",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0689",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0690",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0691",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0692",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0693",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0694",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0695",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0696",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0697",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0698",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0699",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0700",
        "v1",
        "number2_k30_era_seed_0601_0700_20261123_r1",
        ("fc29484fe5a1983477d45f99e4fcd97f1fd7ea70db563fa8f06d62235e808135",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0701",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0702",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0703",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0704",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0705",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0706",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0707",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0708",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0709",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0710",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0711",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0712",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0713",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0714",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0715",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0716",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0717",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0718",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0719",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0720",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0721",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0722",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0723",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0724",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0725",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0726",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0727",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0728",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0729",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0730",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0731",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0732",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0733",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0734",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0735",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0736",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0737",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0738",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0739",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0740",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0741",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0742",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0743",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0744",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0745",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0746",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0747",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0748",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0749",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0750",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0751",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0752",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0753",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0754",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0755",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0756",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0757",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0758",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0759",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0760",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0761",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0762",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0763",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0764",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0765",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0766",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0767",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0768",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0769",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0770",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0771",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0772",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0773",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0774",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0775",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0776",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0777",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0778",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0779",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0780",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0781",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0782",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0783",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0784",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0785",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0786",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0787",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0788",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0789",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0790",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0791",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0792",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0793",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0794",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0795",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0796",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0797",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0798",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0799",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0800",
        "v1",
        "number2_k30_era_seed_0701_0800_20261123_r1",
        ("e6d04aa100f06dced6025ec51b7dd03c2cca89ba4ec95550ad5a835fc8cc88b8",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0801",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0802",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0803",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0804",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0805",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0806",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0807",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0808",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0809",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0810",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0811",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0812",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0813",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0814",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0815",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0816",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0817",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0818",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0819",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0820",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0821",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0822",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0823",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0824",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0825",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0826",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0827",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0828",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0829",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0830",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0831",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0832",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0833",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0834",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0835",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0836",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0837",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0838",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0839",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0840",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0841",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0842",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0843",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0844",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0845",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0846",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0847",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0848",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0849",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0850",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0851",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0852",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0853",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0854",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0855",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0856",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0857",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0858",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0859",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0860",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0861",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0862",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0863",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0864",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0865",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0866",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0867",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0868",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0869",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0870",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0871",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0872",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0873",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0874",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0875",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0876",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0877",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0878",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0879",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0880",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0881",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0882",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0883",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0884",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0885",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0886",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0887",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0888",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0889",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0890",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0891",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0892",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0893",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0894",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0895",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0896",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0897",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0898",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0899",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0900",
        "v1",
        "number2_k30_era_seed_0801_0900_20261123_r1",
        ("d9911f470c4bd72c21370d593cb4eb354e3b58749d5946e5dd2a7f75f6cb8f5a",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0901",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0902",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0903",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0904",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0905",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0906",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0907",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0908",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0909",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0910",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0911",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0912",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0913",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0914",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0915",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0916",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0917",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0918",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0919",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0920",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0921",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0922",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0923",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0924",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0925",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0926",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0927",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0928",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0929",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0930",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0931",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0932",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0933",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0934",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0935",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0936",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0937",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0938",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0939",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0940",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0941",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0942",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0943",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0944",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0945",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0946",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0947",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0948",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0949",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0950",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0951",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0952",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0953",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0954",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0955",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0956",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0957",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0958",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0959",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0960",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0961",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0962",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0963",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0964",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0965",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0966",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0967",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0968",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0969",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0970",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0971",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0972",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0973",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0974",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0975",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0976",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0977",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0978",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0979",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0980",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0981",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0982",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0983",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0984",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0985",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0986",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0987",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0988",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0989",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0990",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0991",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0992",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0993",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0994",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0995",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0996",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0997",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0998",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0999",
        "v1",
        "number2_k30_era_seed_0901_0999_20261123_r1",
        ("bef31c39cf35fcee83db832a50412861e27aa4c8fc6800d4435db31f8b8e3424",),
        "115000057",
        "115000106",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0000",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0001",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0002",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0003",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0004",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0005",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0006",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0007",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0008",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0009",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0010",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0011",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0012",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0013",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0014",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0015",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0016",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0017",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0018",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0019",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0020",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0021",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0022",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0023",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0024",
        "v1",
        "number2_k30_era_fullseed_0000_0024_20261123_r1",
        ("676ee89664cc208d76aa398492ba7e879d2b808df558ed6b34e4402ac67be114",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0025",
        "v1",
        "number2_k30_era_fullseed_0025_0039_20261123_r1",
        ("1294de9946398c8ddf37c902eb6cd97a6773ec46202a233cdf50fd00e2ab6f1f",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0026",
        "v1",
        "number2_k30_era_fullseed_0025_0039_20261123_r1",
        ("1294de9946398c8ddf37c902eb6cd97a6773ec46202a233cdf50fd00e2ab6f1f",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0027",
        "v1",
        "number2_k30_era_fullseed_0025_0039_20261123_r1",
        ("1294de9946398c8ddf37c902eb6cd97a6773ec46202a233cdf50fd00e2ab6f1f",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0028",
        "v1",
        "number2_k30_era_fullseed_0025_0039_20261123_r1",
        ("1294de9946398c8ddf37c902eb6cd97a6773ec46202a233cdf50fd00e2ab6f1f",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0029",
        "v1",
        "number2_k30_era_fullseed_0025_0039_20261123_r1",
        ("1294de9946398c8ddf37c902eb6cd97a6773ec46202a233cdf50fd00e2ab6f1f",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0030",
        "v1",
        "number2_k30_era_fullseed_0025_0039_20261123_r1",
        ("1294de9946398c8ddf37c902eb6cd97a6773ec46202a233cdf50fd00e2ab6f1f",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0031",
        "v1",
        "number2_k30_era_fullseed_0025_0039_20261123_r1",
        ("1294de9946398c8ddf37c902eb6cd97a6773ec46202a233cdf50fd00e2ab6f1f",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0032",
        "v1",
        "number2_k30_era_fullseed_0025_0039_20261123_r1",
        ("1294de9946398c8ddf37c902eb6cd97a6773ec46202a233cdf50fd00e2ab6f1f",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0033",
        "v1",
        "number2_k30_era_fullseed_0025_0039_20261123_r1",
        ("1294de9946398c8ddf37c902eb6cd97a6773ec46202a233cdf50fd00e2ab6f1f",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0034",
        "v1",
        "number2_k30_era_fullseed_0025_0039_20261123_r1",
        ("1294de9946398c8ddf37c902eb6cd97a6773ec46202a233cdf50fd00e2ab6f1f",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0035",
        "v1",
        "number2_k30_era_fullseed_0025_0039_20261123_r1",
        ("1294de9946398c8ddf37c902eb6cd97a6773ec46202a233cdf50fd00e2ab6f1f",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0036",
        "v1",
        "number2_k30_era_fullseed_0025_0039_20261123_r1",
        ("1294de9946398c8ddf37c902eb6cd97a6773ec46202a233cdf50fd00e2ab6f1f",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0037",
        "v1",
        "number2_k30_era_fullseed_0025_0039_20261123_r1",
        ("1294de9946398c8ddf37c902eb6cd97a6773ec46202a233cdf50fd00e2ab6f1f",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0038",
        "v1",
        "number2_k30_era_fullseed_0025_0039_20261123_r1",
        ("1294de9946398c8ddf37c902eb6cd97a6773ec46202a233cdf50fd00e2ab6f1f",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0039",
        "v1",
        "number2_k30_era_fullseed_0025_0039_20261123_r1",
        ("1294de9946398c8ddf37c902eb6cd97a6773ec46202a233cdf50fd00e2ab6f1f",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0040",
        "v1",
        "number2_k30_era_fullseed_0040_0054_20261123_r1",
        ("d5fd9e29c0a85233cc579584a86abdcedff8fc5d3e191d6615b6aed5dee89370",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0041",
        "v1",
        "number2_k30_era_fullseed_0040_0054_20261123_r1",
        ("d5fd9e29c0a85233cc579584a86abdcedff8fc5d3e191d6615b6aed5dee89370",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0042",
        "v1",
        "number2_k30_era_fullseed_0040_0054_20261123_r1",
        ("d5fd9e29c0a85233cc579584a86abdcedff8fc5d3e191d6615b6aed5dee89370",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0043",
        "v1",
        "number2_k30_era_fullseed_0040_0054_20261123_r1",
        ("d5fd9e29c0a85233cc579584a86abdcedff8fc5d3e191d6615b6aed5dee89370",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0044",
        "v1",
        "number2_k30_era_fullseed_0040_0054_20261123_r1",
        ("d5fd9e29c0a85233cc579584a86abdcedff8fc5d3e191d6615b6aed5dee89370",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0045",
        "v1",
        "number2_k30_era_fullseed_0040_0054_20261123_r1",
        ("d5fd9e29c0a85233cc579584a86abdcedff8fc5d3e191d6615b6aed5dee89370",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0046",
        "v1",
        "number2_k30_era_fullseed_0040_0054_20261123_r1",
        ("d5fd9e29c0a85233cc579584a86abdcedff8fc5d3e191d6615b6aed5dee89370",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0047",
        "v1",
        "number2_k30_era_fullseed_0040_0054_20261123_r1",
        ("d5fd9e29c0a85233cc579584a86abdcedff8fc5d3e191d6615b6aed5dee89370",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0048",
        "v1",
        "number2_k30_era_fullseed_0040_0054_20261123_r1",
        ("d5fd9e29c0a85233cc579584a86abdcedff8fc5d3e191d6615b6aed5dee89370",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0049",
        "v1",
        "number2_k30_era_fullseed_0040_0054_20261123_r1",
        ("d5fd9e29c0a85233cc579584a86abdcedff8fc5d3e191d6615b6aed5dee89370",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0050",
        "v1",
        "number2_k30_era_fullseed_0040_0054_20261123_r1",
        ("d5fd9e29c0a85233cc579584a86abdcedff8fc5d3e191d6615b6aed5dee89370",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0051",
        "v1",
        "number2_k30_era_fullseed_0040_0054_20261123_r1",
        ("d5fd9e29c0a85233cc579584a86abdcedff8fc5d3e191d6615b6aed5dee89370",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0052",
        "v1",
        "number2_k30_era_fullseed_0040_0054_20261123_r1",
        ("d5fd9e29c0a85233cc579584a86abdcedff8fc5d3e191d6615b6aed5dee89370",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0053",
        "v1",
        "number2_k30_era_fullseed_0040_0054_20261123_r1",
        ("d5fd9e29c0a85233cc579584a86abdcedff8fc5d3e191d6615b6aed5dee89370",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0054",
        "v1",
        "number2_k30_era_fullseed_0040_0054_20261123_r1",
        ("d5fd9e29c0a85233cc579584a86abdcedff8fc5d3e191d6615b6aed5dee89370",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0055",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0056",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0057",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0058",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0059",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0060",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0061",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0062",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0063",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0064",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0065",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0066",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0067",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0068",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0069",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0070",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0071",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0072",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0073",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0074",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0075",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0076",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0077",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0078",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0079",
        "v1",
        "number2_k30_era_fullseed_0055_0079_20261123_r1",
        ("6af6226ed68aac9a4b3d1c1c5e9c25ea9dfb1aa4c805565f85ff3ca4eee4df13",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0080",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0081",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0082",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0083",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0084",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0085",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0086",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0087",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0088",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0089",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0090",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0091",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0092",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0093",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0094",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0095",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0096",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0097",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0098",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0099",
        "v1",
        "number2_k30_era_fullseed_0080_0099_20261123_r1",
        ("290c01aceb9dd9fd04fd1ec4136516d6cc5cc761a0473b83229af2e5050b2c4d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0100",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0101",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0102",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0103",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0104",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0105",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0106",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0107",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0108",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0109",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0110",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0111",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0112",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0113",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0114",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0115",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0116",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0117",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0118",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0119",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0120",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0121",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0122",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0123",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0124",
        "v1",
        "number2_k30_era_fullseed_0100_0124_20261123_r1",
        (
            "b6d3fce679f8aefc6df4cab6db80941278ce5dc7c7d5cfd365149bc7cf3d03e7",
            "efd9a41c989537a4b1fa53db0f26e1c9707862dfe53b9f4ddaacceeb89e79bd4",
        ),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0125",
        "v1",
        "number2_k30_era_fullseed_0125_0134_20261123_r1",
        ("897165484d074aa621a0cb36bef034ffebeaecc4e2e0a1bc6d873a1699a0012d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0126",
        "v1",
        "number2_k30_era_fullseed_0125_0134_20261123_r1",
        ("897165484d074aa621a0cb36bef034ffebeaecc4e2e0a1bc6d873a1699a0012d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0127",
        "v1",
        "number2_k30_era_fullseed_0125_0134_20261123_r1",
        ("897165484d074aa621a0cb36bef034ffebeaecc4e2e0a1bc6d873a1699a0012d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0128",
        "v1",
        "number2_k30_era_fullseed_0125_0134_20261123_r1",
        ("897165484d074aa621a0cb36bef034ffebeaecc4e2e0a1bc6d873a1699a0012d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0129",
        "v1",
        "number2_k30_era_fullseed_0125_0134_20261123_r1",
        ("897165484d074aa621a0cb36bef034ffebeaecc4e2e0a1bc6d873a1699a0012d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0130",
        "v1",
        "number2_k30_era_fullseed_0125_0134_20261123_r1",
        ("897165484d074aa621a0cb36bef034ffebeaecc4e2e0a1bc6d873a1699a0012d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0131",
        "v1",
        "number2_k30_era_fullseed_0125_0134_20261123_r1",
        ("897165484d074aa621a0cb36bef034ffebeaecc4e2e0a1bc6d873a1699a0012d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0132",
        "v1",
        "number2_k30_era_fullseed_0125_0134_20261123_r1",
        ("897165484d074aa621a0cb36bef034ffebeaecc4e2e0a1bc6d873a1699a0012d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0133",
        "v1",
        "number2_k30_era_fullseed_0125_0134_20261123_r1",
        ("897165484d074aa621a0cb36bef034ffebeaecc4e2e0a1bc6d873a1699a0012d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0134",
        "v1",
        "number2_k30_era_fullseed_0125_0134_20261123_r1",
        ("897165484d074aa621a0cb36bef034ffebeaecc4e2e0a1bc6d873a1699a0012d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0135",
        "v1",
        "number2_k30_era_fullseed_0135_0139_20261123_r1",
        ("c9b4aba85e4460b97278976fb2abf4d3a82ab6a0f3057955d48f355262b39346",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0136",
        "v1",
        "number2_k30_era_fullseed_0135_0139_20261123_r1",
        ("c9b4aba85e4460b97278976fb2abf4d3a82ab6a0f3057955d48f355262b39346",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0137",
        "v1",
        "number2_k30_era_fullseed_0135_0139_20261123_r1",
        ("c9b4aba85e4460b97278976fb2abf4d3a82ab6a0f3057955d48f355262b39346",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0138",
        "v1",
        "number2_k30_era_fullseed_0135_0139_20261123_r1",
        ("c9b4aba85e4460b97278976fb2abf4d3a82ab6a0f3057955d48f355262b39346",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0139",
        "v1",
        "number2_k30_era_fullseed_0135_0139_20261123_r1",
        ("c9b4aba85e4460b97278976fb2abf4d3a82ab6a0f3057955d48f355262b39346",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0140",
        "v1",
        "number2_k30_era_fullseed_0140_0149_20261123_r1",
        ("cce69235065df7ebdacb36e860b7138710e98bcb9d2e12cecdfd8036b9eae07d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0141",
        "v1",
        "number2_k30_era_fullseed_0140_0149_20261123_r1",
        ("cce69235065df7ebdacb36e860b7138710e98bcb9d2e12cecdfd8036b9eae07d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0142",
        "v1",
        "number2_k30_era_fullseed_0140_0149_20261123_r1",
        ("cce69235065df7ebdacb36e860b7138710e98bcb9d2e12cecdfd8036b9eae07d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0143",
        "v1",
        "number2_k30_era_fullseed_0140_0149_20261123_r1",
        ("cce69235065df7ebdacb36e860b7138710e98bcb9d2e12cecdfd8036b9eae07d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0144",
        "v1",
        "number2_k30_era_fullseed_0140_0149_20261123_r1",
        ("cce69235065df7ebdacb36e860b7138710e98bcb9d2e12cecdfd8036b9eae07d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0145",
        "v1",
        "number2_k30_era_fullseed_0140_0149_20261123_r1",
        ("cce69235065df7ebdacb36e860b7138710e98bcb9d2e12cecdfd8036b9eae07d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0146",
        "v1",
        "number2_k30_era_fullseed_0140_0149_20261123_r1",
        ("cce69235065df7ebdacb36e860b7138710e98bcb9d2e12cecdfd8036b9eae07d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0147",
        "v1",
        "number2_k30_era_fullseed_0140_0149_20261123_r1",
        ("cce69235065df7ebdacb36e860b7138710e98bcb9d2e12cecdfd8036b9eae07d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0148",
        "v1",
        "number2_k30_era_fullseed_0140_0149_20261123_r1",
        ("cce69235065df7ebdacb36e860b7138710e98bcb9d2e12cecdfd8036b9eae07d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0149",
        "v1",
        "number2_k30_era_fullseed_0140_0149_20261123_r1",
        ("cce69235065df7ebdacb36e860b7138710e98bcb9d2e12cecdfd8036b9eae07d",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0150",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0151",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0152",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0153",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0154",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0155",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0156",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0157",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0158",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0159",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0160",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0161",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0162",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0163",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0164",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0165",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0166",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0167",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0168",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0169",
        "v1",
        "number2_k30_era_fullseed_0150_0169_20261123_r1",
        ("9c767943dbd26f762576e5314f3d07dadce7c9456836c91749ec663066be7a5b",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0170",
        "v1",
        "number2_k30_era_fullseed_0170_0179_20261123_r1",
        ("d98eacac5c8239afebe8a0ca65cc3a68199e8726bf7d7e40b00364a3c17a5bae",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0171",
        "v1",
        "number2_k30_era_fullseed_0170_0179_20261123_r1",
        ("d98eacac5c8239afebe8a0ca65cc3a68199e8726bf7d7e40b00364a3c17a5bae",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0172",
        "v1",
        "number2_k30_era_fullseed_0170_0179_20261123_r1",
        ("d98eacac5c8239afebe8a0ca65cc3a68199e8726bf7d7e40b00364a3c17a5bae",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0173",
        "v1",
        "number2_k30_era_fullseed_0170_0179_20261123_r1",
        ("d98eacac5c8239afebe8a0ca65cc3a68199e8726bf7d7e40b00364a3c17a5bae",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0174",
        "v1",
        "number2_k30_era_fullseed_0170_0179_20261123_r1",
        ("d98eacac5c8239afebe8a0ca65cc3a68199e8726bf7d7e40b00364a3c17a5bae",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0175",
        "v1",
        "number2_k30_era_fullseed_0170_0179_20261123_r1",
        ("d98eacac5c8239afebe8a0ca65cc3a68199e8726bf7d7e40b00364a3c17a5bae",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0176",
        "v1",
        "number2_k30_era_fullseed_0170_0179_20261123_r1",
        ("d98eacac5c8239afebe8a0ca65cc3a68199e8726bf7d7e40b00364a3c17a5bae",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0177",
        "v1",
        "number2_k30_era_fullseed_0170_0179_20261123_r1",
        ("d98eacac5c8239afebe8a0ca65cc3a68199e8726bf7d7e40b00364a3c17a5bae",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0178",
        "v1",
        "number2_k30_era_fullseed_0170_0179_20261123_r1",
        ("d98eacac5c8239afebe8a0ca65cc3a68199e8726bf7d7e40b00364a3c17a5bae",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0179",
        "v1",
        "number2_k30_era_fullseed_0170_0179_20261123_r1",
        ("d98eacac5c8239afebe8a0ca65cc3a68199e8726bf7d7e40b00364a3c17a5bae",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0180",
        "v1",
        "number2_k30_era_fullseed_0180_0184_20261123_r1",
        ("c80197ded7450570d05915457720e4651ae530704c5ab29533f1f4121ae60012",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0181",
        "v1",
        "number2_k30_era_fullseed_0180_0184_20261123_r1",
        ("c80197ded7450570d05915457720e4651ae530704c5ab29533f1f4121ae60012",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0182",
        "v1",
        "number2_k30_era_fullseed_0180_0184_20261123_r1",
        ("c80197ded7450570d05915457720e4651ae530704c5ab29533f1f4121ae60012",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0183",
        "v1",
        "number2_k30_era_fullseed_0180_0184_20261123_r1",
        ("c80197ded7450570d05915457720e4651ae530704c5ab29533f1f4121ae60012",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0184",
        "v1",
        "number2_k30_era_fullseed_0180_0184_20261123_r1",
        ("c80197ded7450570d05915457720e4651ae530704c5ab29533f1f4121ae60012",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0185",
        "v1",
        "number2_k30_era_fullseed_0185_0189_20261123_r1",
        ("e50eee16011095253aa38610e97adae76f0bb4bc41e844dae352aa1262060156",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0186",
        "v1",
        "number2_k30_era_fullseed_0185_0189_20261123_r1",
        ("e50eee16011095253aa38610e97adae76f0bb4bc41e844dae352aa1262060156",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0187",
        "v1",
        "number2_k30_era_fullseed_0185_0189_20261123_r1",
        ("e50eee16011095253aa38610e97adae76f0bb4bc41e844dae352aa1262060156",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0188",
        "v1",
        "number2_k30_era_fullseed_0185_0189_20261123_r1",
        ("e50eee16011095253aa38610e97adae76f0bb4bc41e844dae352aa1262060156",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0189",
        "v1",
        "number2_k30_era_fullseed_0185_0189_20261123_r1",
        ("e50eee16011095253aa38610e97adae76f0bb4bc41e844dae352aa1262060156",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0190",
        "v1",
        "number2_k30_era_fullseed_0190_0194_20261123_r1",
        ("a8d4687927cef1c1a9289d8fa05271e6dd62336ced1bc496069ec59e06e43796",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0191",
        "v1",
        "number2_k30_era_fullseed_0190_0194_20261123_r1",
        ("a8d4687927cef1c1a9289d8fa05271e6dd62336ced1bc496069ec59e06e43796",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0192",
        "v1",
        "number2_k30_era_fullseed_0190_0194_20261123_r1",
        ("a8d4687927cef1c1a9289d8fa05271e6dd62336ced1bc496069ec59e06e43796",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0193",
        "v1",
        "number2_k30_era_fullseed_0190_0194_20261123_r1",
        ("a8d4687927cef1c1a9289d8fa05271e6dd62336ced1bc496069ec59e06e43796",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0194",
        "v1",
        "number2_k30_era_fullseed_0190_0194_20261123_r1",
        ("a8d4687927cef1c1a9289d8fa05271e6dd62336ced1bc496069ec59e06e43796",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0195",
        "v1",
        "number2_k30_era_fullseed_0195_0199_20261123_r1",
        ("f9b06f2d6724919c67df78b00862d70fa6e54ca109c29ab13fdffd31ff3192b9",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0196",
        "v1",
        "number2_k30_era_fullseed_0195_0199_20261123_r1",
        ("f9b06f2d6724919c67df78b00862d70fa6e54ca109c29ab13fdffd31ff3192b9",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0197",
        "v1",
        "number2_k30_era_fullseed_0195_0199_20261123_r1",
        ("f9b06f2d6724919c67df78b00862d70fa6e54ca109c29ab13fdffd31ff3192b9",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0198",
        "v1",
        "number2_k30_era_fullseed_0195_0199_20261123_r1",
        ("f9b06f2d6724919c67df78b00862d70fa6e54ca109c29ab13fdffd31ff3192b9",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
    (
        "research_biglotto__k30_histseed_638ed055b80ff5e5_0199",
        "v1",
        "number2_k30_era_fullseed_0195_0199_20261123_r1",
        ("f9b06f2d6724919c67df78b00862d70fa6e54ca109c29ab13fdffd31ff3192b9",),
        "96000001",
        "115000056",
        "VERIFIED",
    ),
)


def _add_k30_era_candidate_identities(
    items: dict[tuple[LotteryType, str, str | None], _MutableItem],
) -> int:
    """Register exact candidate identities without asserting their source history."""
    candidates = (
        ("research_biglotto__k30_fixed_414665013", "RESEARCH_STRATEGY"),
        ("research_biglotto__k30_fixed_414671103", "RESEARCH_STRATEGY"),
        ("research_biglotto__k30_fixed_random_control_20261119_r1", "CONTROL_BASELINE"),
    )
    locator = "inventory:k30-era2014-candidate?source_history_provenance_status=UNKNOWN"
    for strategy_id, role in candidates:
        version = "v1-era2014"
        if (LotteryType.BIG_LOTTO, strategy_id, version) in items:
            raise ValueError("K30 era candidate conflicts with an existing inventory item")
        _add_item(
            items,
            lottery_type=LotteryType.BIG_LOTTO,
            strategy_id=strategy_id,
            display_name="K30 era2014 候選策略",
            strategy_version=version,
            source_kind=_K30_MULTISEED_SOURCE_KIND,
            source_locator=locator,
            lifecycle_status=ReplayLifecycleStatus.UNREGISTERED_IDENTIFIED,
            replay_data_status=ReplayDataStatus.NO_HISTORY,
            execution_capability=ReplayExecutionCapability.UNAVAILABLE,
            reconstruction_reason=(
                "Stage candidate identity only; source history provenance is unknown. "
                "History requires an exact Replay Backfill database overlay. "
                "No current native executable binding is registered."
            ),
            source=_source_mapping(
                kind=_K30_MULTISEED_SOURCE_KIND,
                locator=locator,
                strategy_id=strategy_id,
                version=version,
                mapping="exact_stage_candidate_identity",
                status="UNKNOWN",
            ),
            source_statuses=(role, "UNKNOWN"),
        )
    return len(candidates)


def _add_k30_multiseed_stage_identities(
    items: dict[tuple[LotteryType, str, str | None], _MutableItem],
) -> tuple[int, int]:
    """Register staged K30 identities without claiming formal history or execution."""

    identities: set[tuple[LotteryType, str, str | None]] = set()
    for (
        strategy_id,
        strategy_version,
        stage_group,
        run_ids,
        draw_start,
        draw_end,
        provenance_status,
    ) in _K30_MULTISEED_STAGE_SOURCE_ROWS:
        if not run_ids or not draw_start or not draw_end or not provenance_status:
            raise ValueError("K30 staged identity source is incomplete")
        key = (LotteryType.BIG_LOTTO, strategy_id, strategy_version)
        if key not in identities and key in items:
            raise ValueError("K30 multi-seed identity conflicts with an existing inventory item")
        identities.add(key)
        if len(run_ids) == 1:
            run_binding = f"run_id={run_ids[0]}"
        else:
            partition = _K30_MULTISEED_RUN_PARTITION_BY_STAGE.get(stage_group)
            if partition is None:
                run_binding = f"run_ids={','.join(run_ids)}&seed_to_run_binding=UNRESOLVED"
            else:
                (
                    initial_run_id,
                    continuation_run_id,
                    initial_complete_targets,
                    initial_expected_targets,
                    continuation_shared_targets,
                    overlap_cells,
                    link_verified,
                    partition_source_sha256,
                ) = partition
                if (
                    run_ids != (initial_run_id, continuation_run_id)
                    or initial_complete_targets != initial_expected_targets
                    or not link_verified
                ):
                    run_binding = f"run_ids={','.join(run_ids)}&seed_to_run_binding=UNRESOLVED"
                else:
                    run_binding = (
                        f"initial_run_id={initial_run_id}"
                        f"&continuation_shared_run_id={continuation_run_id}"
                        f"&initial_targets_per_strategy={initial_complete_targets}"
                        f"/{initial_expected_targets}"
                        f"&continuation_shared_targets_per_strategy="
                        f"{continuation_shared_targets}"
                        f"&overlap_cells={overlap_cells}&link_verified=true"
                        f"&run_partition_source_sha256={partition_source_sha256}"
                    )
        locator = (
            f"replay-backfill-stage:{stage_group}/MERGE_PENDING.json#{run_binding}"
            f"&target_draw_range={draw_start}..{draw_end}"
            f"&source_history_provenance_status={provenance_status}"
        )
        _add_item(
            items,
            lottery_type=LotteryType.BIG_LOTTO,
            strategy_id=strategy_id,
            display_name="K30 多種子歷史研究候選",
            strategy_version=strategy_version,
            source_kind=_K30_MULTISEED_SOURCE_KIND,
            source_locator=locator,
            lifecycle_status=ReplayLifecycleStatus.UNREGISTERED_IDENTIFIED,
            replay_data_status=ReplayDataStatus.NO_HISTORY,
            execution_capability=ReplayExecutionCapability.UNAVAILABLE,
            reconstruction_reason=_K30_MULTISEED_IDENTITY_REASON,
            source=_source_mapping(
                kind=_K30_MULTISEED_SOURCE_KIND,
                locator=locator,
                strategy_id=strategy_id,
                version=strategy_version,
                mapping="exact_staged_multiseed_identity",
                status=provenance_status,
            ),
            source_statuses=("RESEARCH_STRATEGY", provenance_status),
        )
    return len(identities), len(_K30_MULTISEED_STAGE_SOURCE_ROWS)


def _add_imported_replay_identities(
    items: dict[tuple[LotteryType, str, str | None], _MutableItem],
) -> tuple[int, int]:
    """Register static imported replay-only strategy identities without fabrication."""

    for spec in _IMPORTED_REPLAY_IDENTITIES:
        source_statuses = tuple(
            dict.fromkeys(
                status
                for status in (spec.source_status, *spec.additional_source_statuses)
                if status is not None
            )
        )
        _add_item(
            items,
            lottery_type=spec.lottery_type,
            strategy_id=spec.strategy_id,
            display_name=spec.display_name,
            strategy_version=spec.strategy_version,
            source_kind=spec.source_kind,
            source_locator=spec.source_locator,
            lifecycle_status=ReplayLifecycleStatus.UNREGISTERED_IDENTIFIED,
            replay_data_status=ReplayDataStatus.NO_HISTORY,
            execution_capability=ReplayExecutionCapability.UNAVAILABLE,
            reconstruction_reason=spec.reconstruction_reason,
            source=_source_mapping(
                kind=spec.source_kind,
                locator=spec.source_locator,
                strategy_id=spec.strategy_id,
                version=spec.strategy_version,
                mapping="exact_imported_replay_identity",
                status=spec.source_status,
            ),
            adapter_mapping=None,
            source_statuses=source_statuses,
            native_ticket_count=spec.native_ticket_count,
        )
    count = len(_IMPORTED_REPLAY_IDENTITIES)
    return count, count


def _native_engine_evidence(
    items: dict[tuple[LotteryType, str, str | None], _MutableItem],
) -> tuple[ReplayStrategyBindingEvidence, ...]:
    """Use the same exact bindings the Backfill worker actually accepts."""
    evidence: list[ReplayStrategyBindingEvidence] = []
    for lottery_type in LotteryType:
        bindings, _accounts = native_strategy_inventory(
            lottery_type,
            include_explicit_k5_research=True,
        )
        for binding in bindings:
            strategy = binding.strategy
            key = _identity_key(lottery_type, strategy.strategy_id, strategy.strategy_version)
            if key not in items or isinstance(
                binding.implementation, (SelectionLedgerReplay, NativeSourceReplay)
            ):
                implementation = binding.implementation
                _add_replay_binding_item(
                    items,
                    lottery_type=lottery_type,
                    binding=binding,
                    source_kind="NATIVE_BACKFILL_ENGINE",
                    source_locator="src/lottolab/application/native_replay_inventory.py",
                    implementation_locator=(
                        f"{type(implementation).__module__}.{type(implementation).__qualname__}"
                    ),
                )
                if isinstance(binding.implementation, SelectionLedgerReplay):
                    items[key].replay_data_status = ReplayDataStatus.REBUILDABLE
                    items[
                        key
                    ].reconstruction_reason = (
                        "Selection-period frozen ledger with verified causal history."
                    )
                elif isinstance(binding.implementation, NativeSourceReplay):
                    items[key].replay_data_status = ReplayDataStatus.REBUILDABLE
                    items[key].reconstruction_reason = (
                        "Native source producer runs on strictly prior history."
                    )
            if strategy.strategy_id in _EHG4_NATIVE_STRATEGY_IDS:
                item = items[key]
                implementation_locator = (
                    f"{type(binding.implementation).__module__}."
                    f"{type(binding.implementation).__qualname__}"
                )
                item.adapter_mapping = _primary_adapter_mapping(
                    binding, lottery_type, implementation_locator
                )
                item.execution_capability = ReplayExecutionCapability.EXECUTABLE
                item.replay_data_status = ReplayDataStatus.REBUILDABLE
                item.reconstruction_reason = (
                    "The native EH K5 gate rebuilds a five-ticket portfolio from strictly prior "
                    "draws and the three native source adapters."
                )
                item.native_ticket_count = strategy.native_ticket_count
            evidence.append(
                ReplayStrategyBindingEvidence(
                    lottery_type=lottery_type,
                    strategy_id=strategy.strategy_id,
                    strategy_version=strategy.strategy_version,
                    source_kind="NATIVE_BACKFILL_ENGINE",
                    source_locator=(
                        "src/lottolab/application/native_replay_inventory.py"
                        f"#strategy_id={strategy.strategy_id};version={strategy.strategy_version}"
                        + (
                            f";fingerprint={strategy.fingerprint}"
                            if not isinstance(
                                binding.implementation, (SelectionLedgerReplay, NativeSourceReplay)
                            )
                            else ""
                        )
                    ),
                )
            )
    return tuple(evidence)


@lru_cache(maxsize=1)
def load_replay_strategy_inventory(
    *,
    native_binding_evidence: tuple[ReplayStrategyBindingEvidence, ...] | None = None,
) -> ReplayStrategyInventory:
    """Build the deterministic index from packaged metadata and pinned adapters.

    This loader reads source catalogs and static evidence only.  It does not
    open a database, generate predictions, or modify production lifecycle.
    """

    production = production_catalog()
    descriptors = tuple(production)
    registry = ExecutableRegistry(production)
    full_catalog = load_full_strategy_catalog()
    legacy_statuses, legacy_row_count = _load_legacy_snapshot()
    (
        method_evidence,
        exact_batch_evidence,
        exact_native_evidence,
        evidence_file_count,
        _missing_evidence_files,
        source_integrity_issues,
        exact_native_payload,
    ) = _historical_evidence(full_catalog)
    items: dict[tuple[LotteryType, str, str | None], _MutableItem] = {}

    production_lineages = _add_production_items(
        items,
        descriptors,
        registry,
        legacy_statuses,
    )
    _add_full_catalog_items(
        items,
        full_catalog,
        method_evidence,
        exact_batch_evidence,
        exact_native_evidence,
        production_lineages,
    )

    t539_bindings = t539_replay_bindings()
    Daily539ReplayAdapter(t539_bindings)
    for binding in t539_bindings:
        implementation = binding.implementation
        implementation_locator = (
            f"{type(implementation).__module__}.{type(implementation).__qualname__}"
        )
        _add_replay_binding_item(
            items,
            lottery_type=LotteryType.DAILY_539,
            binding=binding,
            source_kind="T539_REPLAY_ADAPTER",
            source_locator="src/lottolab/application/historical_replay_adapters.py#t539_replay_bindings",
            implementation_locator=implementation_locator,
        )

    p638_bindings = tuple(
        binding_from_p638_spec(spec) for spec in POWERLOTTO_WAVE1_AND_SOURCE_FFT
    )
    for binding in p638_bindings:
        implementation = binding.implementation
        implementation_locator = (
            f"{type(implementation).__module__}.{type(implementation).__qualname__}"
        )
        _add_replay_binding_item(
            items,
            lottery_type=LotteryType.POWER_LOTTO,
            binding=binding,
            source_kind="P638_REPLAY_ADAPTER",
            source_locator="src/lottolab/application/historical_replay_adapters.py#PowerLottoReplayAdapter",
            implementation_locator=implementation_locator,
        )

    p638_wave_groups = (
        (WAVE2_STRATEGIES, "powerlotto_wave2.py"),
        (WAVE3_STRATEGIES, "powerlotto_wave3.py"),
        (WAVE4_STRATEGIES, "powerlotto_wave4.py"),
        (WAVE5_STRATEGIES, "powerlotto_wave5.py"),
        (WAVE6_STRATEGIES, "powerlotto_wave6.py"),
    )
    p638_wave_bindings = tuple(
        binding_from_p638_spec(spec)
        for specs, _source_file in p638_wave_groups
        for spec in specs
    )
    for specs, source_file in p638_wave_groups:
        source_locator = f"src/lottolab/strategies/adapters/{source_file}"
        for spec in specs:
            binding = binding_from_p638_spec(spec)
            implementation = binding.implementation
            implementation_locator = (
                f"{type(implementation).__module__}.{type(implementation).__qualname__}"
            )
            _add_replay_binding_item(
                items,
                lottery_type=LotteryType.POWER_LOTTO,
                binding=binding,
                source_kind="P638_REPLAY_ADAPTER",
                source_locator=source_locator,
                implementation_locator=implementation_locator,
            )

    p638_source_fft_layouts = powerlotto_source_fft_layout_bindings()
    p638_spr4_layouts = tuple(
        spr4_power_binding(candidate)
        for spec in SPR4_SOURCE_STRATEGIES
        for candidate in (spec, spr4_power_layout_spec(spec))
    )
    for binding in p638_spr4_layouts:
        implementation = binding.implementation
        implementation_locator = (
            f"{type(implementation).__module__}.{type(implementation).__qualname__}"
        )
        _add_replay_binding_item(
            items,
            lottery_type=LotteryType.POWER_LOTTO,
            binding=binding,
            source_kind="P638_REPLAY_ADAPTER",
            source_locator="src/lottolab/strategies/adapters/powerlotto_spr4_source_parity.py",
            implementation_locator=implementation_locator,
        )
    for binding in p638_source_fft_layouts:
        implementation = binding.implementation
        implementation_locator = (
            f"{type(implementation).__module__}.{type(implementation).__qualname__}"
        )
        _add_replay_binding_item(
            items,
            lottery_type=LotteryType.POWER_LOTTO,
            binding=binding,
            source_kind="P638_REPLAY_ADAPTER",
            source_locator=(
                "src/lottolab/application/powerlotto_source_fft_layout.py"
                "#powerlotto_source_fft_layout_bindings"
            ),
            implementation_locator=implementation_locator,
        )

    p638_gsv2_bindings = tuple(
        binding_from_p638_spec(spec) for spec in GSV2_POWER_STRATEGIES
    )
    for binding in p638_gsv2_bindings:
        implementation = binding.implementation
        implementation_locator = (
            f"{type(implementation).__module__}.{type(implementation).__qualname__}"
        )
        _add_replay_binding_item(
            items,
            lottery_type=LotteryType.POWER_LOTTO,
            binding=binding,
            source_kind="P638_REPLAY_ADAPTER",
            source_locator="src/lottolab/strategies/adapters/powerlotto_warmup_successors.py",
            implementation_locator=implementation_locator,
        )

    spr4_descriptor_parents = {
        "legacy_biglotto__optimized_ensemble__e05e0fde22d7__source_parity_v1",
        "t539_biglotto_mwsc_3bet__source_parity_v1",
    }
    spr4_descriptor_ids = spr4_descriptor_parents | {
        parent_id + "_layout" for parent_id in spr4_descriptor_parents
    }
    for lottery_type in (LotteryType.BIG_LOTTO, LotteryType.DAILY_539):
        native_bindings, _accounts = native_strategy_inventory(lottery_type)
        for binding in native_bindings:
            if binding.strategy.strategy_id not in spr4_descriptor_ids:
                continue
            implementation = binding.implementation
            implementation_locator = (
                f"{type(implementation).__module__}.{type(implementation).__qualname__}"
            )
            _add_replay_binding_item(
                items,
                lottery_type=lottery_type,
                binding=binding,
                source_kind="SPR4_REPLAY_ADAPTER",
                source_locator="src/lottolab/application/strategy_descriptors/spr4_source_parity.py",
                implementation_locator=implementation_locator,
            )

    code_identities, code_class_row_count = _scan_adapter_code()
    if not any(
        identity.source_path == _POWER_GRAPH_CODE_IDENTITY.source_path
        and identity.class_name == _POWER_GRAPH_CODE_IDENTITY.class_name
        for identity in code_identities
    ):
        # This adapter stores its id and version in module constants, so the AST
        # scanner cannot recover them from class attributes.
        code_identities = (*code_identities, _POWER_GRAPH_CODE_IDENTITY)
        code_class_row_count += 1
    unresolved_code_sources = _add_code_sources(items, code_identities)
    first_batch_count, unresolved_batch_count = _add_first_batch_registry(items, full_catalog)
    exact_native_identity_count, exact_native_row_count = _add_exact_native_artifact(
        items,
        exact_native_payload,
    )
    _add_legacy_snapshot_only_rows(items, legacy_statuses)
    imported_identity_count, imported_row_count = _add_imported_replay_identities(items)
    multiseed_identity_count, multiseed_row_count = _add_k30_multiseed_stage_identities(items)
    era_candidate_count = _add_k30_era_candidate_identities(items)

    engine_evidence = _native_engine_evidence(items)
    resolved_native_binding_evidence = (
        engine_evidence if native_binding_evidence is None else native_binding_evidence
    )
    if not all(
        type(evidence) is ReplayStrategyBindingEvidence
        for evidence in resolved_native_binding_evidence
    ):
        raise ValueError("native_binding_evidence contains an invalid binding identity")
    _block_causality_rejected(items.values())
    _apply_execution_capabilities(items.values(), tuple(resolved_native_binding_evidence))

    source_counts = (
        ReplayStrategySourceCount("PRODUCTION_CATALOG", len(descriptors), len(descriptors)),
        ReplayStrategySourceCount(
            "B649_RESEARCH_CATALOG", len(full_catalog.records), len(full_catalog.records)
        ),
        ReplayStrategySourceCount(
            "B649_REPLAY_ARTIFACT_SUMMARY",
            len(
                {
                    record.strategy_id
                    for record in full_catalog.records
                    if record.legacy_method_id in method_evidence
                    or (record.strategy_id, record.strategy_version) in exact_batch_evidence
                }
            ),
            len(
                {
                    record.strategy_id
                    for record in full_catalog.records
                    if record.legacy_method_id in method_evidence
                    or (record.strategy_id, record.strategy_version) in exact_batch_evidence
                }
            ),
            evidence_file_count,
        ),
        ReplayStrategySourceCount(
            "B649_REPLAY_BATCH_REGISTRY", first_batch_count, first_batch_count
        ),
        ReplayStrategySourceCount(
            "B649_EXACT_REPLAY_BATCH_EVIDENCE",
            len(exact_batch_evidence),
            len(exact_batch_evidence),
        ),
        ReplayStrategySourceCount("T539_REPLAY_ADAPTER", len(t539_bindings), len(t539_bindings)),
        ReplayStrategySourceCount(
            "P638_REPLAY_ADAPTER",
            len(p638_bindings)
            + len(p638_wave_bindings)
            + len(p638_source_fft_layouts)
            + len(p638_gsv2_bindings),
            len(p638_bindings)
            + len(p638_wave_bindings)
            + len(p638_source_fft_layouts)
            + len(p638_gsv2_bindings),
        ),
        ReplayStrategySourceCount(
            "STRATEGY_ADAPTER_CODE",
            len({(item.strategy_id, item.strategy_version) for item in code_identities}),
            code_class_row_count,
        ),
        ReplayStrategySourceCount(
            "LEGACY_CATALOG_SNAPSHOT",
            legacy_row_count,
            legacy_row_count,
        ),
        ReplayStrategySourceCount(
            "EXACT_NATIVE_RANKING_ARTIFACT",
            exact_native_identity_count,
            exact_native_row_count,
        ),
        ReplayStrategySourceCount(
            _IMPORTED_REPLAY_SOURCE_KIND,
            imported_identity_count
            - sum(
                spec.source_kind == _HISTORICAL_RESEARCH_SOURCE_KIND
                for spec in _IMPORTED_REPLAY_IDENTITIES
            ),
            imported_row_count
            - sum(
                spec.source_kind == _HISTORICAL_RESEARCH_SOURCE_KIND
                for spec in _IMPORTED_REPLAY_IDENTITIES
            ),
        ),
        ReplayStrategySourceCount(
            _HISTORICAL_RESEARCH_SOURCE_KIND,
            sum(
                spec.source_kind == _HISTORICAL_RESEARCH_SOURCE_KIND
                for spec in _IMPORTED_REPLAY_IDENTITIES
            ),
            sum(
                spec.source_kind == _HISTORICAL_RESEARCH_SOURCE_KIND
                for spec in _IMPORTED_REPLAY_IDENTITIES
            ),
        ),
        ReplayStrategySourceCount(
            _K30_MULTISEED_SOURCE_KIND,
            multiseed_identity_count + era_candidate_count,
            multiseed_row_count + era_candidate_count,
        ),
    )
    engine_identity_count = sum(
        any(source.source_kind == "NATIVE_BACKFILL_ENGINE" for source in item.sources.values())
        for item in items.values()
    )
    source_counts += (
        ReplayStrategySourceCount(
            "NATIVE_BACKFILL_ENGINE", engine_identity_count, engine_identity_count
        ),
    )
    ordered_items = tuple(
        sorted(
            (item.freeze() for item in items.values()),
            key=lambda item: (
                item.lottery_type.value,
                item.strategy_id,
                item.strategy_version or "",
                item.source_kind,
            ),
        )
    )
    return ReplayStrategyInventory(
        items=ordered_items,
        source_counts=source_counts,
        unresolved_source_count=unresolved_code_sources + unresolved_batch_count,
        source_integrity_issues=source_integrity_issues,
    )


__all__ = ["load_replay_strategy_inventory"]
