"""Calculate a conservative, offline rebuild-space planning envelope.

The output never authorizes or starts a rebuild. It reports UNKNOWN unless
final D/G, a defensible upper bound for J, one coherent window/volume, and all
active reservations are supplied.
"""

from __future__ import annotations

import json
import sys
from typing import Any, cast

from tools.msa_rebuild_space_probe import planning_gib

_GIB = 1 << 30


class _DuplicateJSONKey(ValueError):
    """Raised when one JSON object contains a key more than once."""


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJSONKey
        result[key] = value
    return result


def _nonnegative_int(value: object, name: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a nonnegative integer byte count")
    return value


def _mapping(value: object, name: str) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return cast(dict[str, Any], value)


def _missing_text(value: object) -> bool:
    return not isinstance(value, str) or not value.strip()


def evaluate(payload: object) -> dict[str, object]:
    """Return a planning-only capacity report for a single evidence window."""
    if not isinstance(payload, dict):
        raise ValueError("input must be a JSON object")
    data = cast(dict[str, Any], payload)
    missing: list[str] = []
    if data.get("purpose") != "PLANNING_ONLY":
        raise ValueError("purpose must be PLANNING_ONLY")
    window = _mapping(data.get("window"), "window")
    if window is None:
        missing.append("window")
        window_id = None
        volume_id = None
    else:
        window_id = window.get("id")
        volume_id = window.get("volume_id")
        if _missing_text(window_id):
            missing.append("window.id")
            window_id = None
        if _missing_text(volume_id):
            missing.append("window.volume_id")
            volume_id = None

    measurements = _mapping(data.get("measurements"), "measurements")
    if measurements is None:
        measurements = {}
        missing.append("measurements")
    components: dict[str, int | None] = {}
    for name, final_field in (("D", "final"), ("G", "final")):
        item = _mapping(measurements.get(name), f"measurements.{name}")
        if item is None:
            missing.append(f"measurements.{name}")
            components[name] = None
            continue
        value = item.get("bytes")
        if value is not None:
            value = _nonnegative_int(value, f"measurements.{name}.bytes")
        else:
            missing.append(f"measurements.{name}.bytes")
        component_is_final = item.get(final_field) is True
        if not component_is_final:
            missing.append(f"measurements.{name}.final")
        component_is_continuous = item.get("continuous") is True
        if not component_is_continuous:
            missing.append(f"measurements.{name}.continuous")
        source_is_known = not _missing_text(item.get("source"))
        if not source_is_known:
            missing.append(f"measurements.{name}.source")
        window_matches = item.get("window_id") == window_id and not _missing_text(window_id)
        if not window_matches:
            missing.append(f"measurements.{name}.window_id")
        volume_matches = item.get("volume_id") == volume_id and not _missing_text(volume_id)
        if not volume_matches:
            missing.append(f"measurements.{name}.volume_id")
        components[name] = (
            value
            if component_is_final
            and component_is_continuous
            and source_is_known
            and window_matches
            and volume_matches
            else None
        )

    journal = _mapping(measurements.get("J"), "measurements.J")
    journal_extra: int | None = None
    journal_included: bool | None = None
    if journal is None:
        missing.append("measurements.J")
    else:
        bound = journal.get("upper_bound_bytes")
        if bound is not None:
            bound = _nonnegative_int(bound, "measurements.J.upper_bound_bytes")
        if journal.get("bound_kind") != "UPPER_BOUND" or bound is None:
            missing.append("measurements.J.upper_bound_bytes")
        if _missing_text(journal.get("source")):
            missing.append("measurements.J.source")
        if journal.get("window_id") != window_id or _missing_text(window_id):
            missing.append("measurements.J.window_id")
        if journal.get("volume_id") != volume_id or _missing_text(volume_id):
            missing.append("measurements.J.volume_id")
        accounting = journal.get("accounting")
        if accounting == "ADDITIONAL":
            journal_included = False
            journal_extra = bound
        elif accounting == "INCLUDED_IN_D_OR_G":
            journal_included = True
            journal_extra = 0 if bound is not None else None
        else:
            missing.append("measurements.J.accounting")
        if journal.get("overlap_known") is not True:
            missing.append("measurements.J.overlap_known")

    capacity = _mapping(data.get("capacity"), "capacity")
    available: int | None = None
    reservation_subtraction = 0
    reservations: list[dict[str, object]] = []
    if capacity is None:
        missing.append("capacity")
    else:
        if _missing_text(capacity.get("source")):
            missing.append("capacity.source")
        available_value = capacity.get("available_bytes")
        if available_value is not None:
            available = _nonnegative_int(available_value, "capacity.available_bytes")
        else:
            missing.append("capacity.available_bytes")
        if capacity.get("window_id") != window_id or _missing_text(window_id):
            missing.append("capacity.window_id")
        if capacity.get("volume_id") != volume_id or _missing_text(volume_id):
            missing.append("capacity.volume_id")
        raw_reservations = capacity.get("active_reservations")
        if not isinstance(raw_reservations, list):
            missing.append("capacity.active_reservations")
        else:
            seen: set[str] = set()
            for index, raw in enumerate(cast(list[object], raw_reservations)):
                item = _mapping(raw, f"capacity.active_reservations[{index}]")
                if item is None:
                    missing.append(f"capacity.active_reservations[{index}]")
                    continue
                code = item.get("code")
                if _missing_text(code):
                    missing.append(f"capacity.active_reservations[{index}].code")
                elif isinstance(code, str) and code in seen:
                    raise ValueError(f"duplicate reservation code: {code}")
                elif isinstance(code, str):
                    seen.add(code)
                remaining = item.get("unspent_bytes")
                if remaining is not None:
                    remaining = _nonnegative_int(
                        remaining, f"capacity.active_reservations[{index}].unspent_bytes"
                    )
                else:
                    missing.append(f"capacity.active_reservations[{index}].unspent_bytes")
                included = item.get("included_in_available")
                if type(included) is not bool:
                    missing.append(f"capacity.active_reservations[{index}].included_in_available")
                elif included is False and remaining is not None:
                    reservation_subtraction += remaining
                if item.get("window_id") != window_id or _missing_text(window_id):
                    missing.append(f"capacity.active_reservations[{index}].window_id")
                if item.get("volume_id") != volume_id or _missing_text(volume_id):
                    missing.append(f"capacity.active_reservations[{index}].volume_id")
                reservations.append(
                    {
                        "code": code if isinstance(code, str) else None,
                        "unspent_bytes": remaining,
                        "included_in_available": included,
                    }
                )

    n_gib: int | None = None
    if components["D"] is not None and components["G"] is not None:
        n_gib = planning_gib(components["D"], components["G"])
    required: int | None = None
    if n_gib is not None and journal_extra is not None:
        required = (n_gib + 4) * _GIB + journal_extra
    effective_available: int | None = None
    if available is not None:
        effective_available = max(0, available - reservation_subtraction)
    # A reservation field that could not be accounted for makes available
    # capacity uncertain, even when the aggregate subtraction is known.
    reservation_incomplete = any(
        entry.startswith("capacity.active_reservations") for entry in missing
    )
    if missing or required is None or effective_available is None or reservation_incomplete:
        status = "UNKNOWN"
        gap: int | None = None
    else:
        gap = max(0, required - effective_available)
        status = (
            "CAPACITY_SUFFICIENT_FOR_PLANNING_ONLY"
            if gap == 0
            else "CAPACITY_INSUFFICIENT_FOR_PLANNING_ONLY"
        )

    report: dict[str, object] = {
        "purpose": "PLANNING_ONLY_NOT_EXECUTION_APPROVAL",
        "status": status,
        "window_id": window_id,
        "volume_id": volume_id,
        "D_final_bytes": components["D"],
        "D_source": measurements.get("D", {}).get("source")
        if isinstance(measurements.get("D"), dict)
        else None,
        "G_final_bytes": components["G"],
        "G_source": measurements.get("G", {}).get("source")
        if isinstance(measurements.get("G"), dict)
        else None,
        "J_upper_bound_bytes": journal.get("upper_bound_bytes") if journal else None,
        "J_source": journal.get("source") if journal else None,
        "J_included_in_D_or_G": journal_included,
        "J_added_once_bytes": journal_extra,
        "N_gib": n_gib,
        "base_required_bytes": None if n_gib is None else (n_gib + 4) * _GIB,
        "required_bytes": required,
        "available_bytes": available,
        "capacity_source": capacity.get("source") if capacity else None,
        "reservation_subtraction_bytes": reservation_subtraction,
        "effective_available_bytes": effective_available if not reservation_incomplete else None,
        "gap_bytes": gap,
        "active_reservations": reservations,
        "missing_evidence": sorted(set(missing)),
        "execution_allowed": False,
    }
    return report


def main() -> int:
    try:
        raw = json.load(sys.stdin, object_pairs_hook=_unique_object)
        round_tripped = json.loads(json.dumps(raw, allow_nan=False))
        result = evaluate(round_tripped)
    except _DuplicateJSONKey:
        print(
            json.dumps(
                {
                    "purpose": "PLANNING_ONLY_NOT_EXECUTION_APPROVAL",
                    "status": "INVALID_INPUT",
                    "execution_allowed": False,
                    "missing_evidence": ["stdin.duplicate_json_key"],
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 2
    except (json.JSONDecodeError, TypeError, ValueError) as error:
        print(json.dumps({"status": "INVALID_INPUT", "error": str(error)}, sort_keys=True))
        return 2
    print(json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
