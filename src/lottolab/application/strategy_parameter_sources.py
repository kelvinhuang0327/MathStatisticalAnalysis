"""Fail-closed lookup for audited strategy parameter provenance."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Final, TypeGuard, cast

ParameterSourceCategory = str
ParameterLookaheadStatus = str
ParameterKey = tuple[str, str, str]

_CATEGORIES: Final[frozenset[str]] = frozenset(
    {
        "RULES_OR_MATH",
        "BACKTEST_SELECTED",
        "PORTED_ONLY",
        "SOURCE_UNKNOWN",
        "PENDING_AUDIT",
    }
)
_LOOKAHEAD_STATUSES: Final[frozenset[str]] = frozenset(
    {
        "CONFIRMED_NO_FUTURE",
        "CONFIRMED_FUTURE",
        "UNDETERMINED",
        "NOT_AUDITED",
    }
)
_CATEGORY_TEXT: Final[dict[str, str]] = {
    "RULES_OR_MATH": "參數：由遊戲規則或數學決定",  # noqa: RUF001
    "BACKTEST_SELECTED": "參數：用回測結果挑出，成績偏樂觀",  # noqa: RUF001
    "PORTED_ONLY": "參數：只找到照原程式移植的說明",  # noqa: RUF001
    "SOURCE_UNKNOWN": "參數：來源不明",  # noqa: RUF001
    "PENDING_AUDIT": "參數：尚未稽核",  # noqa: RUF001
}
DEFAULT_PARAMETER_SOURCE_PATH: Final[Path] = (
    Path(__file__).resolve().parents[3] / "config" / "strategy_parameter_sources.json"
)


class _DuplicateJsonKey(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class StrategyParameterSource:
    category: ParameterSourceCategory
    lookahead_status: ParameterLookaheadStatus
    display_text: str
    reason: str | None = None
    group_id: str | None = None


@dataclass(frozen=True, slots=True)
class StrategyParameterSourceRegistry:
    entries: dict[ParameterKey, StrategyParameterSource]
    failure_reason: str | None = None

    @property
    def available(self) -> bool:
        return self.failure_reason is None

    def resolve(
        self, lottery_type: str, strategy_id: str, strategy_version: str
    ) -> StrategyParameterSource:
        if self.failure_reason is not None:
            return _pending_source(self.failure_reason)
        source = self.entries.get((lottery_type, strategy_id, strategy_version))
        if source is None:
            return _pending_source("VERSION_NOT_IN_SOURCE_FILE")
        return source


def _pending_source(reason: str) -> StrategyParameterSource:
    return StrategyParameterSource(
        category="PENDING_AUDIT",
        lookahead_status="NOT_AUDITED",
        display_text=_CATEGORY_TEXT["PENDING_AUDIT"],
        reason=reason,
    )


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


def _entry_key(entry: dict[str, object]) -> ParameterKey | None:
    lottery_type = entry.get("lottery_type")
    strategy_id = entry.get("strategy_id")
    strategy_version = entry.get("strategy_version")
    if not all(
        isinstance(value, str) and value
        for value in (lottery_type, strategy_id, strategy_version)
    ):
        return None
    return (
        cast(str, lottery_type),
        cast(str, strategy_id),
        cast(str, strategy_version),
    )


def load_strategy_parameter_sources(
    path: Path = DEFAULT_PARAMETER_SOURCE_PATH,
) -> StrategyParameterSourceRegistry:
    """Load source labels; malformed registries safely yield pending labels for every row."""

    try:
        payload = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return StrategyParameterSourceRegistry({}, "SOURCE_FILE_MISSING")
    except (OSError, UnicodeDecodeError):
        return StrategyParameterSourceRegistry({}, "SOURCE_FILE_UNREADABLE")

    try:
        document: object = json.loads(payload, object_pairs_hook=_unique_object)
    except _DuplicateJsonKey:
        return StrategyParameterSourceRegistry({}, "DUPLICATE_JSON_KEY")
    except (json.JSONDecodeError, RecursionError, ValueError):
        return StrategyParameterSourceRegistry({}, "SOURCE_FILE_INVALID_JSON")

    if not _is_string_key_object(document) or document.get("schema_version") != 1:
        return StrategyParameterSourceRegistry({}, "SOURCE_FILE_INVALID_SCHEMA")
    raw_entries = document.get("entries")
    if not isinstance(raw_entries, list):
        return StrategyParameterSourceRegistry({}, "SOURCE_FILE_INVALID_SCHEMA")

    entries: dict[ParameterKey, StrategyParameterSource] = {}
    for candidate in cast(list[object], raw_entries):
        if not _is_string_key_object(candidate):
            return StrategyParameterSourceRegistry({}, "SOURCE_FILE_INVALID_ENTRY")
        key = _entry_key(candidate)
        if key is None:
            return StrategyParameterSourceRegistry({}, "SOURCE_FILE_INVALID_ENTRY")
        if key in entries:
            return StrategyParameterSourceRegistry({}, "DUPLICATE_STRATEGY_VERSION")

        category = candidate.get("category")
        if not isinstance(category, str) or category not in _CATEGORIES:
            return StrategyParameterSourceRegistry({}, "UNKNOWN_CATEGORY")
        lookahead_status = candidate.get("lookahead_status")
        if not isinstance(lookahead_status, str) or lookahead_status not in _LOOKAHEAD_STATUSES:
            return StrategyParameterSourceRegistry({}, "UNKNOWN_LOOKAHEAD_STATUS")
        reason = candidate.get("reason")
        group_id = candidate.get("group_id")
        if reason is not None and not isinstance(reason, str):
            return StrategyParameterSourceRegistry({}, "SOURCE_FILE_INVALID_ENTRY")
        if group_id is not None and not isinstance(group_id, str):
            return StrategyParameterSourceRegistry({}, "SOURCE_FILE_INVALID_ENTRY")
        display_text = candidate.get("display_text")
        if not isinstance(display_text, str) or not display_text:
            display_text = _CATEGORY_TEXT[category]
        entries[key] = StrategyParameterSource(
            category=category,
            lookahead_status=lookahead_status,
            display_text=display_text,
            reason=reason,
            group_id=group_id,
        )

    return StrategyParameterSourceRegistry(entries)


def require_strategy_parameter_sources(
    path: Path = DEFAULT_PARAMETER_SOURCE_PATH,
) -> StrategyParameterSourceRegistry:
    """Load source labels fail-closed; raise if the registry is missing or malformed."""
    registry = load_strategy_parameter_sources(path)
    if not registry.available:
        raise ValueError(
            f"strategy parameter sources unavailable: {registry.failure_reason}"
        )
    return registry


def confirmed_future_parameter_keys(
    registry: StrategyParameterSourceRegistry,
) -> frozenset[ParameterKey]:
    """Return all keys confirmed to use future data."""
    if not registry.available:
        raise ValueError(
            f"strategy parameter sources unavailable: {registry.failure_reason}"
        )
    return frozenset(
        key
        for key, source in registry.entries.items()
        if source.lookahead_status == "CONFIRMED_FUTURE"
    )


def is_confirmed_future_parameter(
    lottery_type: str,
    strategy_id: str,
    strategy_version: str,
    *,
    path: Path = DEFAULT_PARAMETER_SOURCE_PATH,
) -> bool:
    """Return True if this strategy version is marked CONFIRMED_FUTURE."""
    registry = require_strategy_parameter_sources(path)
    return (
        registry.resolve(lottery_type, strategy_id, strategy_version).lookahead_status
        == "CONFIRMED_FUTURE"
    )


def source_fields_for_row(
    registry: StrategyParameterSourceRegistry,
    *,
    lottery_type: str,
    strategy_id: str,
    strategy_version: str,
) -> dict[str, object]:
    source = registry.resolve(lottery_type, strategy_id, strategy_version)
    return {
        "parameter_source_category": source.category,
        "parameter_lookahead_status": source.lookahead_status,
        "parameter_source_text": source.display_text,
        "parameter_source_reason": source.reason,
        "parameter_source_group_id": source.group_id,
    }


def parameter_source_counts(
    rows: list[dict[str, object]],
) -> dict[str, int]:
    counts = {
        "RULES_OR_MATH": 0,
        "BACKTEST_SELECTED": 0,
        "PORTED_ONLY": 0,
        "SOURCE_UNKNOWN": 0,
        "PENDING_AUDIT": 0,
    }
    for row in rows:
        category = row.get("parameter_source_category")
        if isinstance(category, str) and category in counts:
            counts[category] += 1
    return counts


def parameter_lookahead_counts(rows: list[dict[str, object]]) -> dict[str, int]:
    counts = {
        "CONFIRMED_NO_FUTURE": 0,
        "CONFIRMED_FUTURE": 0,
        "UNDETERMINED": 0,
        "NOT_AUDITED": 0,
    }
    for row in rows:
        status = row.get("parameter_lookahead_status")
        if isinstance(status, str) and status in counts:
            counts[status] += 1
    return counts

