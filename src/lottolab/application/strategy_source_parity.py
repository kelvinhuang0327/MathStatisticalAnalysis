"""Fail-closed lookup for audited strategy-to-source parity conclusions."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Final, Literal, TypeGuard, cast

SourceParityConclusion = Literal[
    "SAME", "TIE_ONLY", "DIFFERENT", "UNSEEDED", "UNRESOLVED", "NO_ORIGINAL"
]
StrategySourceParityKey = tuple[str, str, str]

CONCLUSIONS: Final[frozenset[str]] = frozenset(
    {"SAME", "TIE_ONLY", "DIFFERENT", "UNSEEDED", "UNRESOLVED", "NO_ORIGINAL"}
)
LOTTERY_TYPES: Final[frozenset[str]] = frozenset(
    {"BIG_LOTTO", "DAILY_539", "POWER_LOTTO"}
)
DEFAULT_STRATEGY_SOURCE_PARITY_PATH: Final[Path] = (
    Path(__file__).resolve().parents[3] / "config" / "strategy_source_parity.json"
)
BLOCKING_CONCLUSIONS: Final[frozenset[str]] = frozenset({"DIFFERENT", "UNRESOLVED"})


class _DuplicateJsonKey(ValueError):
    pass


class StrategySourceParityError(ValueError):
    """The audited parity registry is missing or invalid."""

    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__(f"strategy source parity registry: {reason_code}")


@dataclass(frozen=True, slots=True)
class StrategySourceParity:
    lottery_type: str
    strategy_id: str
    strategy_version: str
    conclusion: SourceParityConclusion
    compared_periods: int
    different_periods: int | None
    reason: str
    evidence_path: str
    repaired_strategy_id: str | None = None
    inherited_from_strategy_id: str | None = None

    @property
    def blocks_activation(self) -> bool:
        return self.conclusion in BLOCKING_CONCLUSIONS

    @property
    def key(self) -> StrategySourceParityKey:
        return (self.lottery_type, self.strategy_id, self.strategy_version)


@dataclass(frozen=True, slots=True)
class StrategySourceParityRegistry:
    entries: dict[StrategySourceParityKey, StrategySourceParity]
    source_path: Path
    source_sha256: str

    def resolve(
        self, lottery_type: str, strategy_id: str, strategy_version: str
    ) -> StrategySourceParity | None:
        """Return an audited conclusion, or None when this strategy was not checked."""
        return self.entries.get((lottery_type, strategy_id, strategy_version))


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


def _required_text(entry: dict[str, object], field: str) -> str:
    value = entry.get(field)
    if not isinstance(value, str) or not value.strip():
        raise StrategySourceParityError("INVALID_ENTRY")
    return value


def _optional_text(entry: dict[str, object], field: str) -> str | None:
    value = entry.get(field)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise StrategySourceParityError("INVALID_ENTRY")
    return value


def _period_count(
    entry: dict[str, object], field: str, *, allow_unknown: bool = False
) -> int | None:
    value = entry.get(field)
    if value is None and allow_unknown:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise StrategySourceParityError("INVALID_ENTRY")
    return value


def _parse_entry(value: object) -> StrategySourceParity:
    if not _is_string_key_object(value):
        raise StrategySourceParityError("INVALID_ENTRY")
    lottery_type = _required_text(value, "lottery_type")
    if lottery_type not in LOTTERY_TYPES:
        raise StrategySourceParityError("UNKNOWN_LOTTERY_TYPE")
    strategy_id = _required_text(value, "strategy_id")
    strategy_version = _required_text(value, "strategy_version")
    raw_conclusion = _required_text(value, "conclusion")
    if raw_conclusion not in CONCLUSIONS:
        raise StrategySourceParityError("UNKNOWN_CONCLUSION")
    compared_periods = _period_count(value, "compared_periods")
    if compared_periods is None:
        raise StrategySourceParityError("INVALID_PERIOD_COUNTS")
    different_periods = _period_count(value, "different_periods", allow_unknown=True)
    if raw_conclusion == "NO_ORIGINAL":
        if compared_periods != 0 or different_periods is not None:
            raise StrategySourceParityError("INVALID_PERIOD_COUNTS")
    elif compared_periods <= 0 or (
        different_periods is not None and different_periods > compared_periods
    ):
        raise StrategySourceParityError("INVALID_PERIOD_COUNTS")
    reason = _required_text(value, "reason")
    evidence_path = _required_text(value, "evidence_path")
    if (
        Path(evidence_path).is_absolute()
        or PureWindowsPath(evidence_path).is_absolute()
        or PureWindowsPath(evidence_path).drive
        or ".." in Path(evidence_path).parts
        or ".." in PureWindowsPath(evidence_path).parts
    ):
        raise StrategySourceParityError("INVALID_EVIDENCE_PATH")
    repaired_strategy_id = _optional_text(value, "repaired_strategy_id")
    inherited_from_strategy_id = _optional_text(value, "inherited_from_strategy_id")
    if raw_conclusion == "DIFFERENT" and different_periods is not None and different_periods <= 0:
        raise StrategySourceParityError("INVALID_PERIOD_COUNTS")
    if raw_conclusion == "SAME" and different_periods != 0:
        raise StrategySourceParityError("INVALID_PERIOD_COUNTS")
    if strategy_id.endswith("_layout") and inherited_from_strategy_id is None:
        raise StrategySourceParityError("LAYOUT_PARENT_REQUIRED")
    if inherited_from_strategy_id == strategy_id:
        raise StrategySourceParityError("INVALID_LAYOUT_PARENT")
    return StrategySourceParity(
        lottery_type=lottery_type,
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        conclusion=cast(SourceParityConclusion, raw_conclusion),
        compared_periods=compared_periods,
        different_periods=different_periods,
        reason=reason,
        evidence_path=evidence_path,
        repaired_strategy_id=repaired_strategy_id,
        inherited_from_strategy_id=inherited_from_strategy_id,
    )


def load_strategy_source_parity(
    path: Path = DEFAULT_STRATEGY_SOURCE_PARITY_PATH,
) -> StrategySourceParityRegistry:
    """Load a fully validated registry; never turn malformed input into no restrictions."""
    try:
        payload = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise StrategySourceParityError("FILE_MISSING") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise StrategySourceParityError("FILE_UNREADABLE") from exc

    try:
        document: object = json.loads(payload, object_pairs_hook=_unique_object)
    except _DuplicateJsonKey as exc:
        raise StrategySourceParityError("DUPLICATE_JSON_KEY") from exc
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise StrategySourceParityError("INVALID_JSON") from exc

    if not _is_string_key_object(document):
        raise StrategySourceParityError("INVALID_SCHEMA")
    schema_version = document.get("schema_version")
    if (
        isinstance(schema_version, bool)
        or not isinstance(schema_version, int)
        or schema_version != 1
    ):
        raise StrategySourceParityError("INVALID_SCHEMA")
    raw_entries = document.get("entries")
    if not isinstance(raw_entries, list):
        raise StrategySourceParityError("INVALID_SCHEMA")

    entries: dict[StrategySourceParityKey, StrategySourceParity] = {}
    for raw_entry in cast(list[object], raw_entries):
        entry = _parse_entry(raw_entry)
        if entry.key in entries:
            raise StrategySourceParityError("DUPLICATE_STRATEGY_VERSION")
        entries[entry.key] = entry
    for entry in entries.values():
        if entry.inherited_from_strategy_id is None:
            continue
        parents = tuple(
            candidate
            for candidate in entries.values()
            if candidate.lottery_type == entry.lottery_type
            and candidate.strategy_id == entry.inherited_from_strategy_id
        )
        if not parents:
            raise StrategySourceParityError("LAYOUT_PARENT_MISSING")
        if any(parent.conclusion != entry.conclusion for parent in parents):
            raise StrategySourceParityError("LAYOUT_CONCLUSION_MISMATCH")
    return StrategySourceParityRegistry(
        entries,
        path,
        hashlib.sha256(payload.encode("utf-8")).hexdigest(),
    )
