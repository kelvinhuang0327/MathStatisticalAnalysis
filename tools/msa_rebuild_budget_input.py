"""Turn one offline probe report into an R8T planning input.

This adapter reads one JSON object from stdin. It never reads files, opens a
database, measures host capacity, or authorizes a rebuild.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from itertools import pairwise
from typing import Any, cast

_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_CONTINUOUS = {
    "CONTINUOUS",
    "INITIAL_DELTA_ABSENT_ALLOWED",
    "CONTINUOUS_AFTER_INITIAL_ABSENCE",
}
_PRIMARY_ROLES = {"delta", "clone"}


class _DuplicateJSONKey(ValueError):
    """Raised when a JSON object repeats a key."""


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJSONKey
        result[key] = value
    return result


def _valid_continuity(role: str, statuses: list[str]) -> bool:
    if not statuses or any(status not in _CONTINUOUS for status in statuses):
        return False
    if role == "clone":
        return all(status == "CONTINUOUS" for status in statuses)
    if all(status == "CONTINUOUS" for status in statuses):
        return True
    if statuses[0] != "INITIAL_DELTA_ABSENT_ALLOWED":
        return False
    established = False
    for status in statuses[1:]:
        if status == "INITIAL_DELTA_ABSENT_ALLOWED" and not established:
            continue
        if status == "CONTINUOUS_AFTER_INITIAL_ABSENCE":
            established = True
            continue
        return False
    return established


def _mapping(value: object) -> dict[str, Any] | None:
    if type(value) is not dict:
        return None
    return cast(dict[str, Any], value)


def _label(value: object) -> bool:
    return isinstance(value, str) and _LABEL.fullmatch(value) is not None


def _byte_count(value: object) -> bool:
    return type(value) is int and value >= 0


def _same_window(
    item: dict[str, Any],
    prefix: str,
    window_id: str | None,
    volume_id: str | None,
    missing: list[str],
) -> None:
    if not _label(window_id) or item.get("window_id") != window_id:
        missing.append(f"{prefix}.window_id")
    if not _label(volume_id) or item.get("volume_id") != volume_id:
        missing.append(f"{prefix}.volume_id")


def _source(value: object, field: str, missing: list[str]) -> str | None:
    if not _label(value):
        missing.append(field)
        return None
    return cast(str, value)


def prepare(payload: object) -> dict[str, object]:
    """Return an R8T input only when one coherent window is fully evidenced."""
    missing: list[str] = []
    try:
        data = json.loads(json.dumps(payload, allow_nan=False))
    except (TypeError, ValueError):
        return {
            "purpose": "PLANNING_ONLY_NOT_EXECUTION_APPROVAL",
            "status": "UNKNOWN",
            "execution_allowed": False,
            "missing_evidence": ["input.json_roundtrip"],
        }
    root = _mapping(data)
    if root is None or root.get("purpose") != "PLANNING_ONLY":
        return {
            "purpose": "PLANNING_ONLY_NOT_EXECUTION_APPROVAL",
            "status": "UNKNOWN",
            "execution_allowed": False,
            "missing_evidence": ["purpose.PLANNING_ONLY"],
        }

    window = _mapping(root.get("window"))
    if window is None:
        missing.append("window")
        window_id = None
        volume_id = None
        start_time = None
        end_time = None
    else:
        window_id = window.get("id") if _label(window.get("id")) else None
        volume_id = window.get("volume_id") if _label(window.get("volume_id")) else None
        if window_id is None:
            missing.append("window.id")
        if volume_id is None:
            missing.append("window.volume_id")
        raw_start = window.get("start_time_ns")
        raw_end = window.get("end_time_ns")
        start_time = raw_start if _byte_count(raw_start) else None
        end_time = raw_end if _byte_count(raw_end) else None
        if start_time is None:
            missing.append("window.start_time_ns")
        if end_time is None:
            missing.append("window.end_time_ns")
        if start_time is not None and end_time is not None and start_time >= end_time:
            missing.append("window.time_order")

    report = _mapping(root.get("report"))
    report_source: str | None = None
    report_sha: str | None = None
    report_data: dict[str, Any] | None = None
    if report is None:
        missing.append("report")
    else:
        report_source = _source(report.get("source"), "report.source", missing)
        _same_window(report, "report", window_id, volume_id, missing)
        report_json = report.get("json")
        if not isinstance(report_json, str):
            missing.append("report.json")
        else:
            report_sha = hashlib.sha256(report_json.encode("utf-8")).hexdigest()
            claimed_sha = report.get("sha256")
            if not isinstance(claimed_sha, str) or claimed_sha != report_sha:
                missing.append("report.sha256")
            try:
                parsed = json.loads(report_json, object_pairs_hook=_unique_object)
                report_data = _mapping(json.loads(json.dumps(parsed, allow_nan=False)))
            except _DuplicateJSONKey:
                missing.append("report.json.duplicate_key")
                report_data = None
            except (json.JSONDecodeError, TypeError, ValueError):
                report_data = None
            if report_data is None and "report.json.duplicate_key" not in missing:
                missing.append("report.json_object")

    completion = _mapping(root.get("completion"))
    if completion is None:
        missing.append("completion")
    else:
        if completion.get("status") != "COMPLETED":
            missing.append("completion.status.COMPLETED")
        _source(completion.get("source"), "completion.source", missing)
        _same_window(completion, "completion", window_id, volume_id, missing)
        if completion.get("final_delta_confirmed") is not True:
            missing.append("completion.final_delta_confirmed")
        if completion.get("final_clone_growth_confirmed") is not True:
            missing.append("completion.final_clone_growth_confirmed")

    phases: list[dict[str, Any]] = []
    delta_bytes: int | None = None
    clone_growth_bytes: int | None = None
    continuity: dict[str, bool] = {"delta": False, "clone": False}
    continuity_sequences: dict[str, list[str]] = {"delta": [], "clone": []}
    sidecar_replaced = False
    extra_lower_bound: int | None = None
    journal_lower_bound: int | None = None
    if report_data is not None:
        raw_phases = report_data.get("phases")
        if not isinstance(raw_phases, list):
            missing.append("report.phases.at_least_two")
        else:
            raw_phase_list = cast(list[object], raw_phases)
            if len(raw_phase_list) < 2:
                missing.append("report.phases.at_least_two")
            for raw_phase in raw_phase_list:
                phase = _mapping(raw_phase)
                sample = _mapping(phase.get("sample")) if phase is not None else None
                if phase is None or sample is None:
                    missing.append("report.phases.sample")
                    continue
                phases.append(phase)
                raw_replaced = phase.get("sidecar_replaced")
                if not isinstance(raw_replaced, list) or any(
                    not isinstance(path, str) for path in cast(list[object], raw_replaced)
                ):
                    missing.append("report.phases.sidecar_replaced")
                elif raw_replaced:
                    sidecar_replaced = True
                time_ns = sample.get("time_ns")
                if not _byte_count(time_ns):
                    missing.append("report.phases.time_ns")
            times: list[int] = []
            for phase in phases:
                sample = _mapping(phase.get("sample"))
                time_ns = sample.get("time_ns") if sample is not None else None
                if _byte_count(time_ns):
                    times.append(cast(int, time_ns))
            if len(times) == len(phases) and len(times) >= 2:
                if any(right <= left for left, right in pairwise(times)):
                    missing.append("report.phases.time_order")
                if start_time is not None and times[0] != start_time:
                    missing.append("report.window.start_time_ns")
                if end_time is not None and times[-1] != end_time:
                    missing.append("report.window.end_time_ns")
            else:
                missing.append("report.phases.time_sequence")

            final_phase = phases[-1] if phases else None
            final_observed = (
                _mapping(final_phase.get("observed")) if final_phase is not None else None
            )
            raw_delta = report_data.get("final_delta_bytes")
            if not _byte_count(raw_delta):
                missing.append("report.final_delta_bytes")
            else:
                delta_bytes = cast(int, raw_delta)
                observed_delta = final_observed.get("delta_bytes") if final_observed else None
                if not _byte_count(observed_delta) or observed_delta != delta_bytes:
                    missing.append("report.final_delta_matches_last_phase")
            raw_growth = (
                final_observed.get("clone_growth_bytes") if final_observed is not None else None
            )
            if not _byte_count(raw_growth):
                missing.append("report.final_clone_growth_bytes")
            else:
                clone_growth_bytes = cast(int, raw_growth)

            for role in ("delta", "clone"):
                for phase_index, phase in enumerate(phases):
                    raw_continuity = phase.get("primary_continuity")
                    prefix = f"report.phases[{phase_index}].primary_continuity.{role}"
                    if not isinstance(raw_continuity, list):
                        missing.append(f"{prefix}.present")
                        continue
                    matches: list[dict[str, Any]] = []
                    seen_roles: set[str] = set()
                    for item in cast(list[object], raw_continuity):
                        continuity_item = _mapping(item)
                        if continuity_item is None:
                            missing.append(f"report.phases[{phase_index}].primary_continuity.item")
                            continue
                        item_role = continuity_item.get("role")
                        if type(item_role) is not str or item_role not in _PRIMARY_ROLES:
                            missing.append(f"report.phases[{phase_index}].primary_continuity.role")
                            continue
                        if item_role in seen_roles:
                            missing.append(
                                f"report.phases[{phase_index}].primary_continuity.duplicate_role"
                            )
                        seen_roles.add(item_role)
                        if item_role == role:
                            matches.append(continuity_item)
                    if len(matches) != 1:
                        missing.append(f"{prefix}.unique")
                        continue
                    state = matches[0].get("status")
                    if type(state) is not str:
                        missing.append(f"{prefix}.status_type")
                        continue
                    continuity_sequences[role].append(state)
                role_valid = len(continuity_sequences[role]) == len(phases) and _valid_continuity(
                    role, continuity_sequences[role]
                )
                continuity[role] = role_valid
                if not role_valid:
                    missing.append(f"report.phases.primary_continuity.{role}.sequence")

        def phase_peak_lower_bound(*, observed_field: str, observed_parent: str) -> int | None:
            positive: list[int] = []
            for index, phase in enumerate(phases):
                if observed_parent == "observed":
                    observed = _mapping(phase.get("observed"))
                    if observed is None:
                        missing.append(f"report.phases[{index}].observed")
                        continue
                    if observed_field not in observed:
                        missing.append(f"report.phases[{index}].observed.{observed_field}")
                        continue
                    value = observed.get(observed_field)
                    prefix = f"report.phases[{index}].observed.{observed_field}"
                else:
                    if observed_field not in phase:
                        missing.append(f"report.phases[{index}].{observed_field}")
                        continue
                    value = phase[observed_field]
                    prefix = f"report.phases[{index}].{observed_field}"
                if value is None:
                    continue
                if not _byte_count(value):
                    missing.append(f"{prefix}.nonnegative_integer")
                    continue
                if value > 0:
                    positive.append(cast(int, value))
            return max(positive, default=None)

        def validate_peak_summary(field: str, expected: int | None) -> int | None:
            if field not in report_data:
                missing.append(f"report.{field}")
                return None
            value = report_data[field]
            if value is not None and not _byte_count(value):
                missing.append(f"report.{field}.nonnegative_integer_or_null")
                return None
            if value != expected:
                missing.append(f"report.{field}.matches_phase_peak")
                return None
            return expected

        extra_expected = phase_peak_lower_bound(
            observed_field="extra_private_bytes",
            observed_parent="observed",
        )
        journal_expected = phase_peak_lower_bound(
            observed_field="journal_private_bytes",
            observed_parent="phase",
        )
        extra_lower_bound = validate_peak_summary("extra_peak_lower_bound_bytes", extra_expected)
        journal_lower_bound = validate_peak_summary(
            "journal_peak_lower_bound_bytes", journal_expected
        )

    measurement_sources = _mapping(root.get("measurement_sources"))
    if measurement_sources is None:
        missing.append("measurement_sources")
        d_source = None
        g_source = None
    else:
        d_metadata = _mapping(measurement_sources.get("D"))
        g_metadata = _mapping(measurement_sources.get("G"))
        if d_metadata is None:
            missing.append("measurement_sources.D")
            d_source = None
        else:
            d_source = _source(d_metadata.get("source"), "measurement_sources.D.source", missing)
            _same_window(d_metadata, "measurement_sources.D", window_id, volume_id, missing)
        if g_metadata is None:
            missing.append("measurement_sources.G")
            g_source = None
        else:
            g_source = _source(g_metadata.get("source"), "measurement_sources.G.source", missing)
            _same_window(g_metadata, "measurement_sources.G", window_id, volume_id, missing)

    journal = _mapping(root.get("J"))
    if journal is None:
        missing.append("J")
        j_bound = None
        j_source = None
        j_accounting = None
    else:
        raw_bound = journal.get("upper_bound_bytes")
        j_bound = raw_bound if _byte_count(raw_bound) else None
        if j_bound is None:
            missing.append("J.upper_bound_bytes")
        if journal.get("bound_kind") != "UPPER_BOUND":
            missing.append("J.bound_kind.UPPER_BOUND")
        if journal.get("bound_basis") != "INDEPENDENT_WHOLE_WINDOW_UPPER_BOUND":
            missing.append("J.bound_basis.INDEPENDENT_WHOLE_WINDOW_UPPER_BOUND")
        if journal.get("coverage_scope") != "WHOLE_WINDOW":
            missing.append("J.coverage_scope.WHOLE_WINDOW")
        j_source = _source(journal.get("source"), "J.source", missing)
        _same_window(journal, "J", window_id, volume_id, missing)
        j_accounting = journal.get("accounting")
        if j_accounting not in ("ADDITIONAL", "INCLUDED_IN_D_OR_G"):
            missing.append("J.accounting")
        if journal.get("overlap_known") is not True:
            missing.append("J.overlap_known")
        if j_bound is not None:
            lower_bounds = [
                item for item in (extra_lower_bound, journal_lower_bound) if item is not None
            ]
            if lower_bounds and j_bound < max(lower_bounds):
                missing.append("J.upper_bound_covers_observed_lower_bound")
        if sidecar_replaced and journal.get("covers_sidecar_replacements") is not True:
            missing.append("J.covers_sidecar_replacements")

    capacity = _mapping(root.get("capacity"))
    if capacity is None:
        missing.append("capacity")
        available = None
        capacity_source = None
        reservations: list[dict[str, object]] = []
    else:
        raw_available = capacity.get("available_bytes")
        available = raw_available if _byte_count(raw_available) else None
        if available is None:
            missing.append("capacity.available_bytes")
        capacity_source = _source(capacity.get("source"), "capacity.source", missing)
        _same_window(capacity, "capacity", window_id, volume_id, missing)
        raw_reservations = capacity.get("active_reservations")
        reservations = []
        if not isinstance(raw_reservations, list):
            missing.append("capacity.active_reservations")
        else:
            seen_codes: set[str] = set()
            for index, raw_reservation in enumerate(cast(list[object], raw_reservations)):
                reservation = _mapping(raw_reservation)
                prefix = f"capacity.active_reservations[{index}]"
                if reservation is None:
                    missing.append(prefix)
                    continue
                code = reservation.get("code")
                if not _label(code):
                    missing.append(f"{prefix}.code")
                elif cast(str, code) in seen_codes:
                    missing.append("capacity.active_reservations.duplicate_code")
                else:
                    seen_codes.add(cast(str, code))
                raw_unspent = reservation.get("unspent_bytes")
                unspent = raw_unspent if _byte_count(raw_unspent) else None
                if unspent is None:
                    missing.append(f"{prefix}.unspent_bytes")
                included = reservation.get("included_in_available")
                if type(included) is not bool:
                    missing.append(f"{prefix}.included_in_available")
                _same_window(reservation, prefix, window_id, volume_id, missing)
                reservations.append(
                    {
                        "code": code if _label(code) else None,
                        "unspent_bytes": unspent,
                        "included_in_available": included if type(included) is bool else None,
                        "window_id": reservation.get("window_id"),
                        "volume_id": reservation.get("volume_id"),
                    }
                )

    result: dict[str, object] = {
        "purpose": "PLANNING_ONLY_NOT_EXECUTION_APPROVAL",
        "status": "UNKNOWN" if missing else "READY_FOR_R8T_EVALUATE",
        "probe_report_source": report_source,
        "probe_report_sha256": report_sha,
        "sidecar_replacement_observed": sidecar_replaced,
        "execution_allowed": False,
        "missing_evidence": sorted(set(missing)),
    }
    if not missing:
        result["r8t_input"] = {
            "purpose": "PLANNING_ONLY",
            "window": {"id": window_id, "volume_id": volume_id},
            "measurements": {
                "D": {
                    "bytes": delta_bytes,
                    "final": completion is not None,
                    "continuous": continuity["delta"],
                    "source": d_source,
                    "window_id": window_id,
                    "volume_id": volume_id,
                },
                "G": {
                    "bytes": clone_growth_bytes,
                    "final": completion is not None,
                    "continuous": continuity["clone"],
                    "source": g_source,
                    "window_id": window_id,
                    "volume_id": volume_id,
                },
                "J": {
                    "upper_bound_bytes": j_bound,
                    "bound_kind": "UPPER_BOUND",
                    "bound_basis": "INDEPENDENT_WHOLE_WINDOW_UPPER_BOUND",
                    "coverage_scope": "WHOLE_WINDOW",
                    "covers_sidecar_replacements": journal is not None
                    and journal.get("covers_sidecar_replacements") is True,
                    "accounting": j_accounting,
                    "overlap_known": True,
                    "source": j_source,
                    "window_id": window_id,
                    "volume_id": volume_id,
                },
            },
            "capacity": {
                "available_bytes": available,
                "source": capacity_source,
                "window_id": window_id,
                "volume_id": volume_id,
                "active_reservations": reservations,
            },
        }
    return result


def main() -> int:
    try:
        raw = json.load(sys.stdin, object_pairs_hook=_unique_object)
        round_tripped = json.loads(json.dumps(raw, allow_nan=False))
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
    except (json.JSONDecodeError, TypeError, ValueError):
        print(
            json.dumps(
                {
                    "purpose": "PLANNING_ONLY_NOT_EXECUTION_APPROVAL",
                    "status": "INVALID_INPUT",
                    "execution_allowed": False,
                    "missing_evidence": ["stdin.single_json_object"],
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 2
    result = prepare(round_tripped)
    print(json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
