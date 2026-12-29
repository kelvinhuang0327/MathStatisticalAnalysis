"""Versioned parent-dependency provenance for ranking eligibility."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Final, TypeGuard, cast

from lottolab.application.strategy_parameter_sources import (
    ParameterKey,
    StrategyParameterSource,
    StrategyParameterSourceRegistry,
)

DEFAULT_PARAMETER_DEPENDENCY_PATH: Final[Path] = (
    Path(__file__).resolve().parents[3]
    / "config"
    / "strategy_parameter_dependencies.json"
)

@dataclass(frozen=True, slots=True)
class StrategyParameterDependency:
    parent_key: ParameterKey
    roles: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StrategyParameterDependencyRegistry:
    entries: dict[ParameterKey, tuple[StrategyParameterDependency, ...]]
    failure_reason: str | None = None

    @property
    def available(self) -> bool:
        return self.failure_reason is None


@dataclass(frozen=True, slots=True)
class ParameterDependencyResolution:
    lookahead_status: str
    dependency_status: str
    dependency_uncertain: bool
    reason: str | None


class _DuplicateJsonKey(ValueError):
    pass


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJsonKey(key)
        result[key] = value
    return result


def _is_string_key_object(value: object) -> TypeGuard[dict[str, object]]:
    if not isinstance(value, dict):
        return False
    return all(isinstance(key, str) for key in cast(dict[object, object], value))


def _parameter_key(value: object) -> ParameterKey | None:
    if not _is_string_key_object(value):
        return None
    lottery_type = value.get("lottery_type")
    strategy_id = value.get("strategy_id")
    strategy_version = value.get("strategy_version")
    if not all(
        isinstance(part, str) and part
        for part in (lottery_type, strategy_id, strategy_version)
    ):
        return None
    return cast(str, lottery_type), cast(str, strategy_id), cast(str, strategy_version)


def load_strategy_parameter_dependencies(
    path: Path = DEFAULT_PARAMETER_DEPENDENCY_PATH,
) -> StrategyParameterDependencyRegistry:
    """Load exact-version parent edges; malformed input is never treated as safe."""

    try:
        payload = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return StrategyParameterDependencyRegistry({}, "DEPENDENCY_FILE_MISSING")
    except (OSError, UnicodeDecodeError):
        return StrategyParameterDependencyRegistry({}, "DEPENDENCY_FILE_UNREADABLE")

    try:
        document: object = json.loads(payload, object_pairs_hook=_unique_object)
    except _DuplicateJsonKey:
        return StrategyParameterDependencyRegistry({}, "DUPLICATE_JSON_KEY")
    except (json.JSONDecodeError, RecursionError, ValueError):
        return StrategyParameterDependencyRegistry({}, "DEPENDENCY_FILE_INVALID_JSON")

    if not _is_string_key_object(document) or document.get("schema_version") != 1:
        return StrategyParameterDependencyRegistry({}, "DEPENDENCY_FILE_INVALID_SCHEMA")
    raw_entries = document.get("entries")
    if not isinstance(raw_entries, list):
        return StrategyParameterDependencyRegistry({}, "DEPENDENCY_FILE_INVALID_SCHEMA")

    entries: dict[ParameterKey, tuple[StrategyParameterDependency, ...]] = {}
    for candidate in cast(list[object], raw_entries):
        if not _is_string_key_object(candidate):
            return StrategyParameterDependencyRegistry({}, "DEPENDENCY_FILE_INVALID_ENTRY")
        key = _parameter_key(candidate)
        parents = candidate.get("parents")
        if key is None or not isinstance(parents, list) or not parents:
            return StrategyParameterDependencyRegistry({}, "DEPENDENCY_FILE_INVALID_ENTRY")
        if key in entries:
            return StrategyParameterDependencyRegistry({}, "DUPLICATE_DEPENDENT_VERSION")

        parsed_parents: list[StrategyParameterDependency] = []
        seen_parents: set[ParameterKey] = set()
        for raw_parent in cast(list[object], parents):
            parent_key = _parameter_key(raw_parent)
            if parent_key is None or not _is_string_key_object(raw_parent):
                return StrategyParameterDependencyRegistry({}, "DEPENDENCY_FILE_INVALID_PARENT")
            roles = raw_parent.get("roles")
            if (
                not isinstance(roles, list)
                or not roles
                or parent_key == key
            ):
                return StrategyParameterDependencyRegistry({}, "DEPENDENCY_FILE_INVALID_PARENT")
            role_objects = cast(list[object], roles)
            if any(not isinstance(role, str) or not role for role in role_objects):
                return StrategyParameterDependencyRegistry({}, "DEPENDENCY_FILE_INVALID_PARENT")
            role_values = cast(list[str], role_objects)
            if len(set(role_values)) != len(role_values):
                return StrategyParameterDependencyRegistry({}, "DEPENDENCY_FILE_INVALID_PARENT")
            if parent_key in seen_parents:
                return StrategyParameterDependencyRegistry({}, "DUPLICATE_PARENT_VERSION")
            seen_parents.add(parent_key)
            parsed_parents.append(
                StrategyParameterDependency(parent_key, tuple(role_values))
            )
        entries[key] = tuple(parsed_parents)

    return StrategyParameterDependencyRegistry(entries)


def require_strategy_parameter_dependencies(
    path: Path = DEFAULT_PARAMETER_DEPENDENCY_PATH,
) -> StrategyParameterDependencyRegistry:
    registry = load_strategy_parameter_dependencies(path)
    if not registry.available:
        raise ValueError(
            f"strategy parameter dependencies unavailable: {registry.failure_reason}"
        )
    return registry


def _format_key(key: ParameterKey) -> str:
    return f"{key[0]}:{key[1]}@{key[2]}"


def _direct_source(
    sources: StrategyParameterSourceRegistry,
    key: ParameterKey,
) -> StrategyParameterSource:
    return sources.resolve(*key)


def _missing_parent_status(
    sources: StrategyParameterSourceRegistry,
    key: ParameterKey,
) -> str:
    if not sources.available:
        return "UNRESOLVED"
    if any(
        known_key[0] == key[0] and known_key[1] == key[1]
        for known_key in sources.entries
    ):
        return "VERSION_MISMATCH"
    return "MISSING_PARENT"


def resolve_parameter_dependency(
    key: ParameterKey,
    sources: StrategyParameterSourceRegistry,
    dependencies: StrategyParameterDependencyRegistry,
) -> ParameterDependencyResolution:
    """Resolve direct and transitive lookahead evidence for one exact version."""

    if not dependencies.available:
        return ParameterDependencyResolution(
            "NOT_AUDITED",
            "UNRESOLVED",
            True,
            f"DEPENDENCY_UNRESOLVED: {dependencies.failure_reason}",
        )

    def walk(
        current: ParameterKey,
        active: tuple[ParameterKey, ...],
    ) -> ParameterDependencyResolution:
        if current in active:
            cycle = (*active[active.index(current) :], current)
            return ParameterDependencyResolution(
                "UNDETERMINED",
                "CYCLE",
                True,
                "DEPENDENCY_CYCLE: " + " -> ".join(_format_key(item) for item in cycle),
            )

        direct = _direct_source(sources, current)
        if direct.lookahead_status == "CONFIRMED_FUTURE":
            return ParameterDependencyResolution(
                "CONFIRMED_FUTURE",
                "CONFIRMED_FUTURE",
                False,
                "DIRECT_CONFIRMED_FUTURE: "
                f"{_format_key(current)}: {direct.reason or direct.display_text}",
            )

        parents = dependencies.entries.get(current)
        if parents is None:
            return ParameterDependencyResolution(
                direct.lookahead_status,
                "NONE",
                False,
                direct.reason,
            )

        child_results = [walk(parent.parent_key, (*active, current)) for parent in parents]
        future_results = [
            (parent, result)
            for parent, result in zip(parents, child_results, strict=True)
            if result.lookahead_status == "CONFIRMED_FUTURE"
        ]
        if future_results:
            inherited: list[str] = []
            for parent, result in future_results:
                roles = ",".join(parent.roles)
                inherited.append(
                    f"{_format_key(parent.parent_key)} roles={roles}"
                    + (f"; {result.reason}" if result.reason else "")
                )
            return ParameterDependencyResolution(
                "CONFIRMED_FUTURE",
                "CONFIRMED_FUTURE",
                False,
                "DEPENDENCY_CONFIRMED_FUTURE: " + " | ".join(inherited),
            )

        unresolved: list[str] = []
        issue_status = "UNRESOLVED"
        for parent, result in zip(parents, child_results, strict=True):
            parent_source = _direct_source(sources, parent.parent_key)
            if result.dependency_status == "CYCLE":
                issue_status = "CYCLE"
            elif parent_source.reason == "VERSION_NOT_IN_SOURCE_FILE":
                issue_status = _missing_parent_status(sources, parent.parent_key)
            elif issue_status != "CYCLE" and (
                result.dependency_uncertain
                or result.lookahead_status != "CONFIRMED_NO_FUTURE"
            ):
                issue_status = "UNRESOLVED"
            if (
                result.dependency_uncertain
                or result.lookahead_status != "CONFIRMED_NO_FUTURE"
            ):
                unresolved.append(
                    f"{_format_key(parent.parent_key)} roles={','.join(parent.roles)} "
                    f"status={result.lookahead_status}"
                    + (f"; {result.reason}" if result.reason else "")
                )

        if unresolved:
            lookahead = (
                direct.lookahead_status
                if direct.lookahead_status in {"UNDETERMINED", "NOT_AUDITED"}
                else "UNDETERMINED"
            )
            return ParameterDependencyResolution(
                lookahead,
                issue_status,
                True,
                f"DEPENDENCY_{issue_status}: " + " | ".join(unresolved),
            )

        return ParameterDependencyResolution(
            direct.lookahead_status,
            "CONFIRMED_NO_FUTURE",
            False,
            direct.reason,
        )

    return walk(key, ())


def resolve_all_parameter_dependencies(
    sources: StrategyParameterSourceRegistry,
    dependencies: StrategyParameterDependencyRegistry,
) -> dict[ParameterKey, ParameterDependencyResolution]:
    keys = set(sources.entries) | set(dependencies.entries)
    for parents in dependencies.entries.values():
        keys.update(parent.parent_key for parent in parents)
    return {
        key: resolve_parameter_dependency(key, sources, dependencies)
        for key in keys
    }


def resolved_source_fields_for_row(
    sources: StrategyParameterSourceRegistry,
    *,
    lottery_type: str,
    strategy_id: str,
    strategy_version: str,
    dependencies: StrategyParameterDependencyRegistry | None = None,
    dependencies_path: Path | None = None,
) -> dict[str, object]:
    """Return existing source fields with transitive dependency evidence applied."""

    from lottolab.application.strategy_parameter_sources import source_fields_for_row

    active_dependencies = (
        dependencies
        if dependencies is not None
        else require_strategy_parameter_dependencies(
            dependencies_path or DEFAULT_PARAMETER_DEPENDENCY_PATH
        )
    )
    fields = source_fields_for_row(
        sources,
        lottery_type=lottery_type,
        strategy_id=strategy_id,
        strategy_version=strategy_version,
    )
    resolution = resolve_parameter_dependency(
        (lottery_type, strategy_id, strategy_version), sources, active_dependencies
    )
    if resolution.dependency_status == "NONE":
        return fields
    fields["parameter_lookahead_status"] = resolution.lookahead_status
    if resolution.reason is not None and resolution.reason.startswith(
        "DEPENDENCY_CONFIRMED_FUTURE:"
    ):
        fields["parameter_source_text"] = "參數依賴：母策略已確認使用未來資料"  # noqa: RUF001
        fields["parameter_source_reason"] = resolution.reason
    elif resolution.dependency_uncertain:
        fields["parameter_source_text"] = "參數依賴：來源或版本無法核實"  # noqa: RUF001
        fields["parameter_source_reason"] = resolution.reason
    elif resolution.reason is not None:
        fields["parameter_source_reason"] = resolution.reason
    return fields
