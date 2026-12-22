from __future__ import annotations

import hashlib
import io
import json
import sys
from typing import Any, cast

import pytest
from tools.msa_rebuild_budget_input import main, prepare
from tools.msa_rebuild_space_probe import Reading, Sample, summarize

_WINDOW_ID = "synthetic-window-1"
_VOLUME_ID = "synthetic-volume-1"


def _sealed_report(
    *,
    initial_delta_absent: bool = False,
    absent_phases: int = 1,
    phase_count: int = 2,
    delta_missing_after_identity: bool = False,
    final_delta: int | None = 100,
    final_growth: int = 50,
    continuity: str = "CONTINUOUS",
    clone_continuity: str = "CONTINUOUS",
    extra_lower_bound: int | None = 5,
    journal_lower_bound: int | None = 5,
    reverse_time: bool = False,
    observed_peak: int | None = 155,
    sidecar_replaced: bool = False,
) -> tuple[str, str]:
    phase_count = max(2, phase_count, absent_phases if initial_delta_absent else 2)
    times = list(range(10, 10 + phase_count * 10, 10))
    journal_bytes = journal_lower_bound
    temp_bytes = (
        max(0, extra_lower_bound - (journal_bytes or 0)) if extra_lower_bound is not None else None
    )
    effective_delta = 100 if final_delta is None else final_delta
    if observed_peak is not None:
        final_growth = max(
            0, observed_peak - effective_delta - (temp_bytes or 0) - (journal_bytes or 0)
        )

    samples: list[Sample] = []
    appeared = False
    for index, time_ns in enumerate(times):
        delta_is_absent = initial_delta_absent and index < absent_phases
        delta_is_missing_late = delta_missing_after_identity and index == len(times) - 1
        if delta_is_absent or delta_is_missing_late:
            delta = Reading("/synthetic/private/delta", ("delta",), issue="ABSENT")
        else:
            appeared = True
            delta_identity = (1, 1, 1)
            if continuity == "BROKEN_IDENTITY_REPLACED" and index == len(times) - 1:
                delta_identity = (1, 2, 1)
            delta = Reading(
                "/synthetic/private/delta",
                ("delta",),
                delta_identity,
                50 if index == 0 else effective_delta,
                512,
            )
        clone_identity = (2, 2, 2)
        if clone_continuity == "BROKEN_IDENTITY_REPLACED" and index == len(times) - 1:
            clone_identity = (2, 3, 2)
        growth = final_growth if index == len(times) - 1 else 0
        clone = Reading(
            "/synthetic/private/clone",
            ("clone",),
            clone_identity,
            200 + growth,
            512,
            200 + growth,
        )
        if journal_bytes is None:
            journal = Reading("/synthetic/private/journal", ("journal",), issue="ABSENT")
        else:
            journal_identity = (3, 3, 3)
            if sidecar_replaced and index == len(times) - 1:
                journal_identity = (3, 4, 3)
            journal = Reading(
                "/synthetic/private/journal",
                ("journal",),
                journal_identity,
                journal_bytes,
                512,
                journal_bytes,
            )
        if temp_bytes is None:
            temp = Reading("/synthetic/private/temp", ("temp",), issue="ABSENT")
        else:
            temp = Reading(
                "/synthetic/private/temp",
                ("temp",),
                (4, 4, 4),
                temp_bytes,
                512,
                temp_bytes,
            )
        samples.append(Sample(f"synthetic-{index}", time_ns, (delta, clone, journal, temp)))

    report_data = json.loads(
        summarize(samples, final_delta=appeared and final_delta is not None).to_json()
    )
    if reverse_time:
        report_data["phases"][0]["sample"]["time_ns"] = 20
        report_data["phases"][-1]["sample"]["time_ns"] = 10
    report_json = json.dumps(report_data, separators=(",", ":"), allow_nan=False)
    return report_json, hashlib.sha256(report_json.encode("utf-8")).hexdigest()


def _input(**overrides: object) -> dict[str, Any]:
    report_json, report_sha = _sealed_report()
    value: dict[str, Any] = {
        "purpose": "PLANNING_ONLY",
        "window": {
            "id": _WINDOW_ID,
            "volume_id": _VOLUME_ID,
            "start_time_ns": 10,
            "end_time_ns": 20,
        },
        "completion": {
            "status": "COMPLETED",
            "source": "synthetic-completion-record",
            "window_id": _WINDOW_ID,
            "volume_id": _VOLUME_ID,
            "final_delta_confirmed": True,
            "final_clone_growth_confirmed": True,
        },
        "report": {
            "json": report_json,
            "sha256": report_sha,
            "source": "synthetic-probe-report",
            "window_id": _WINDOW_ID,
            "volume_id": _VOLUME_ID,
        },
        "measurement_sources": {
            "D": {
                "source": "synthetic-final-delta",
                "window_id": _WINDOW_ID,
                "volume_id": _VOLUME_ID,
            },
            "G": {
                "source": "synthetic-final-clone-growth",
                "window_id": _WINDOW_ID,
                "volume_id": _VOLUME_ID,
            },
        },
        "J": {
            "upper_bound_bytes": 10,
            "bound_kind": "UPPER_BOUND",
            "bound_basis": "INDEPENDENT_WHOLE_WINDOW_UPPER_BOUND",
            "coverage_scope": "WHOLE_WINDOW",
            "covers_sidecar_replacements": True,
            "source": "synthetic-journal-upper-bound",
            "accounting": "ADDITIONAL",
            "overlap_known": True,
            "window_id": _WINDOW_ID,
            "volume_id": _VOLUME_ID,
        },
        "capacity": {
            "available_bytes": 20 * (1 << 30),
            "source": "synthetic-capacity-observation",
            "window_id": _WINDOW_ID,
            "volume_id": _VOLUME_ID,
            "active_reservations": [],
        },
    }
    value.update(overrides)
    return json.loads(json.dumps(value, allow_nan=False))


def _set_report(value: dict[str, Any], report_json: str) -> None:
    value["report"]["json"] = report_json
    value["report"]["sha256"] = hashlib.sha256(report_json.encode("utf-8")).hexdigest()


def _set_phase_peaks(
    value: dict[str, Any], extra_values: list[int | None], journal_values: list[int | None]
) -> dict[str, Any]:
    report_data = json.loads(value["report"]["json"])
    phases = report_data["phases"]
    assert len(phases) == len(extra_values) == len(journal_values)
    for phase, extra, journal in zip(phases, extra_values, journal_values, strict=True):
        phase["observed"]["extra_private_bytes"] = extra
        phase["journal_private_bytes"] = journal
    report_data["extra_peak_lower_bound_bytes"] = max(
        (value for value in extra_values if value is not None and value > 0), default=None
    )
    report_data["journal_peak_lower_bound_bytes"] = max(
        (value for value in journal_values if value is not None and value > 0), default=None
    )
    report_json = json.dumps(report_data, separators=(",", ":"), allow_nan=False)
    _set_report(value, report_json)
    return report_data


def test_complete_window_produces_only_a_redacted_r8t_input() -> None:
    source = _input()

    result = prepare(source)

    assert result["status"] == "READY_FOR_R8T_EVALUATE"
    assert result["execution_allowed"] is False
    assert result["missing_evidence"] == []
    r8t = result["r8t_input"]
    assert isinstance(r8t, dict)
    measurements = cast(dict[str, object], r8t["measurements"])
    d = cast(dict[str, object], measurements["D"])
    g = cast(dict[str, object], measurements["G"])
    journal = cast(dict[str, object], measurements["J"])
    assert d["bytes"] == 100
    assert g["bytes"] == 50
    assert journal["upper_bound_bytes"] == 10
    encoded = json.dumps(result, sort_keys=True)
    assert "/synthetic/private/report-path" not in encoded
    assert result["probe_report_sha256"] == source["report"]["sha256"]


def test_initially_absent_delta_can_be_evidenced_by_continuous_final_delta() -> None:
    report_json, report_sha = _sealed_report(initial_delta_absent=True)
    value = _input()
    value["report"]["json"] = report_json
    value["report"]["sha256"] = report_sha

    result = prepare(value)

    assert result["status"] == "READY_FOR_R8T_EVALUATE"
    assert result["execution_allowed"] is False
    r8t = result["r8t_input"]
    assert isinstance(r8t, dict)
    measurements = cast(dict[str, object], r8t["measurements"])
    delta = cast(dict[str, object], measurements["D"])
    assert delta["continuous"] is True


def test_actual_probe_json_allows_multiple_initial_absences_then_recovery() -> None:
    report_json, report_sha = _sealed_report(
        initial_delta_absent=True, absent_phases=2, phase_count=4
    )
    value = _input()
    value["report"]["json"] = report_json
    value["report"]["sha256"] = report_sha
    value["window"]["end_time_ns"] = 40

    result = prepare(value)

    assert result["status"] == "READY_FOR_R8T_EVALUATE"
    assert result["execution_allowed"] is False


def test_delta_must_recover_after_initial_absence_and_stay_continuous() -> None:
    report_json, report_sha = _sealed_report(
        initial_delta_absent=True, absent_phases=3, phase_count=3
    )
    value = _input()
    value["report"]["json"] = report_json
    value["report"]["sha256"] = report_sha
    result = prepare(value)
    assert result["status"] == "UNKNOWN"
    assert "report.phases.primary_continuity.delta.sequence" in cast(
        list[object], result["missing_evidence"]
    )

    report_json, report_sha = _sealed_report(
        initial_delta_absent=True,
        phase_count=3,
        delta_missing_after_identity=True,
    )
    value = _input()
    value["report"]["json"] = report_json
    value["report"]["sha256"] = report_sha
    result = prepare(value)
    assert result["status"] == "UNKNOWN"
    assert "report.phases.primary_continuity.delta.sequence" in cast(
        list[object], result["missing_evidence"]
    )


def test_clone_identity_replacement_and_delta_identity_replacement_are_unknown() -> None:
    for report_json, report_sha in (
        _sealed_report(clone_continuity="BROKEN_IDENTITY_REPLACED"),
        _sealed_report(continuity="BROKEN_IDENTITY_REPLACED"),
    ):
        value = _input()
        value["report"]["json"] = report_json
        value["report"]["sha256"] = report_sha
        result = prepare(value)
        assert result["status"] == "UNKNOWN"
        assert "r8t_input" not in result


def test_sidecar_replacement_needs_an_independent_whole_window_bound() -> None:
    report_json, report_sha = _sealed_report(sidecar_replaced=True)
    value = _input()
    value["report"]["json"] = report_json
    value["report"]["sha256"] = report_sha
    value["J"]["covers_sidecar_replacements"] = False

    result = prepare(value)

    assert result["status"] == "UNKNOWN"
    assert result["sidecar_replacement_observed"] is True
    assert "J.covers_sidecar_replacements" in cast(list[object], result["missing_evidence"])

    value["J"]["covers_sidecar_replacements"] = True
    result = prepare(value)
    assert result["status"] == "READY_FOR_R8T_EVALUATE"
    assert result["execution_allowed"] is False


def test_journal_upper_bound_is_not_inferred_from_total_peak() -> None:
    report_json, report_sha = _sealed_report(observed_peak=7_966_138_368)
    value = _input()
    value["report"]["json"] = report_json
    value["report"]["sha256"] = report_sha

    result = prepare(value)

    assert result["status"] == "READY_FOR_R8T_EVALUATE"
    r8t = cast(dict[str, Any], result["r8t_input"])
    journal = cast(dict[str, Any], r8t["measurements"]["J"])
    assert journal["upper_bound_bytes"] == 10
    assert journal["bound_basis"] == "INDEPENDENT_WHOLE_WINDOW_UPPER_BOUND"
    assert result["execution_allowed"] is False


def test_primary_roles_cannot_repeat_and_final_delta_rejects_bool() -> None:
    report_data = json.loads(_sealed_report()[0])
    report_data["phases"][0]["primary_continuity"].append(
        {"role": "delta", "path": "/synthetic/private/duplicate", "status": "CONTINUOUS"}
    )
    report_json = json.dumps(report_data, separators=(",", ":"), allow_nan=False)
    value = _input()
    _set_report(value, report_json)
    result = prepare(value)
    assert result["status"] == "UNKNOWN"
    assert "report.phases[0].primary_continuity.duplicate_role" in cast(
        list[object], result["missing_evidence"]
    )

    report_data = json.loads(_sealed_report()[0])
    report_data["phases"][-1]["observed"]["delta_bytes"] = True
    report_json = json.dumps(report_data, separators=(",", ":"), allow_nan=False)
    value = _input()
    _set_report(value, report_json)
    result = prepare(value)
    assert result["status"] == "UNKNOWN"
    assert "report.final_delta_matches_last_phase" in cast(list[object], result["missing_evidence"])


def test_duplicate_keys_in_both_json_layers_are_rejected(monkeypatch: Any) -> None:
    report_json, _ = _sealed_report()
    duplicated_report = report_json.replace(
        '"final_delta_bytes":100', '"final_delta_bytes":100,"final_delta_bytes":100', 1
    )
    value = _input()
    value["report"]["json"] = duplicated_report
    value["report"]["sha256"] = hashlib.sha256(duplicated_report.encode()).hexdigest()
    result = prepare(value)
    assert result["status"] == "UNKNOWN"
    assert "report.json.duplicate_key" in cast(list[object], result["missing_evidence"])

    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO('{"purpose":"PLANNING_ONLY","purpose":"PLANNING_ONLY"}'),
    )
    exit_code = main()
    assert exit_code == 2


def test_stopped_report_is_unknown_even_with_large_capacity_and_lower_bound() -> None:
    report_json, report_sha = _sealed_report(
        final_delta=None,
        final_growth=50,
        observed_peak=7_966_138_368,
    )
    value = _input()
    value["report"]["json"] = report_json
    value["report"]["sha256"] = report_sha
    value["completion"]["status"] = "STOPPED"
    value["completion"]["final_delta_confirmed"] = False
    value["capacity"]["available_bytes"] = 100 * (1 << 30)

    result = prepare(value)

    assert result["status"] == "UNKNOWN"
    assert result["execution_allowed"] is False
    assert "r8t_input" not in result
    missing = cast(list[object], result["missing_evidence"])
    assert "completion.status.COMPLETED" in missing
    assert "report.final_delta_bytes" in missing


def test_report_hash_mismatch_blocks_conversion() -> None:
    value = _input()
    value["report"]["sha256"] = "0" * 64

    result = prepare(value)

    assert result["status"] == "UNKNOWN"
    assert "report.sha256" in cast(list[object], result["missing_evidence"])


def test_reversed_time_window_and_replaced_primary_are_unknown() -> None:
    report_json, report_sha = _sealed_report(reverse_time=True)
    value = _input()
    value["report"]["json"] = report_json
    value["report"]["sha256"] = report_sha

    result = prepare(value)

    assert result["status"] == "UNKNOWN"
    assert "report.phases.time_order" in cast(list[object], result["missing_evidence"])

    report_json, report_sha = _sealed_report(continuity="BROKEN_IDENTITY_REPLACED")
    value = _input()
    value["report"]["json"] = report_json
    value["report"]["sha256"] = report_sha
    result = prepare(value)
    assert result["status"] == "UNKNOWN"
    assert "report.phases.primary_continuity.delta.sequence" in cast(
        list[object], result["missing_evidence"]
    )

    report_data = json.loads(_sealed_report()[0])
    report_data["phases"][0]["primary_continuity"][0]["status"] = True
    report_json = json.dumps(report_data, separators=(",", ":"), allow_nan=False)
    value = _input()
    _set_report(value, report_json)
    result = prepare(value)
    assert result["status"] == "UNKNOWN"
    assert "report.phases[0].primary_continuity.delta.status_type" in cast(
        list[object], result["missing_evidence"]
    )

    report_data = json.loads(_sealed_report()[0])
    report_data["phases"][0]["primary_continuity"][0]["status"] = "BROKEN_IDENTITY_MISSING"
    report_json = json.dumps(report_data, separators=(",", ":"), allow_nan=False)
    value = _input()
    value["report"]["json"] = report_json
    value["report"]["sha256"] = hashlib.sha256(report_json.encode("utf-8")).hexdigest()
    result = prepare(value)
    assert result["status"] == "UNKNOWN"
    assert "report.phases.primary_continuity.delta.sequence" in cast(
        list[object], result["missing_evidence"]
    )


def test_journal_upper_bound_must_cover_same_window_observed_lower_bound() -> None:
    report_json, report_sha = _sealed_report(extra_lower_bound=12, journal_lower_bound=11)
    value = _input()
    value["report"]["json"] = report_json
    value["report"]["sha256"] = report_sha
    value["J"]["upper_bound_bytes"] = 10

    result = prepare(value)

    assert result["status"] == "UNKNOWN"
    assert "J.upper_bound_covers_observed_lower_bound" in cast(
        list[object], result["missing_evidence"]
    )


def test_middle_phase_extra_and_journal_peaks_are_both_preserved() -> None:
    value = _input()
    report_data = _set_phase_peaks(value, [31, 4], [43, 5])
    value["J"]["upper_bound_bytes"] = 43

    result = prepare(value)

    assert result["status"] == "READY_FOR_R8T_EVALUATE"
    assert report_data["extra_peak_lower_bound_bytes"] == 31
    assert report_data["journal_peak_lower_bound_bytes"] == 43
    assert result["execution_allowed"] is False
    r8t = cast(dict[str, Any], result["r8t_input"])
    journal = cast(dict[str, Any], r8t["measurements"]["J"])
    assert journal["upper_bound_bytes"] == 43


@pytest.mark.parametrize(
    ("summary_field", "wrong_value"),
    [
        ("extra_peak_lower_bound_bytes", 30),
        ("extra_peak_lower_bound_bytes", 32),
        ("journal_peak_lower_bound_bytes", 42),
        ("journal_peak_lower_bound_bytes", 44),
        ("extra_peak_lower_bound_bytes", True),
        ("journal_peak_lower_bound_bytes", -1),
    ],
)
def test_phase_peak_summary_mismatch_and_invalid_types_are_unknown(
    summary_field: str, wrong_value: object
) -> None:
    value = _input()
    report_data = _set_phase_peaks(value, [31, 4], [43, 5])
    report_data[summary_field] = wrong_value
    report_json = json.dumps(report_data, separators=(",", ":"), allow_nan=False)
    _set_report(value, report_json)

    result = prepare(value)

    assert result["status"] == "UNKNOWN"
    assert result["execution_allowed"] is False
    assert "r8t_input" not in result
    reasons = cast(list[object], result["missing_evidence"])
    assert any(summary_field in str(reason) for reason in reasons)


def test_null_phase_peaks_follow_probe_positive_peak_contract() -> None:
    value = _input()
    report_data = _set_phase_peaks(value, [None, 0], [0, None])

    result = prepare(value)

    assert report_data["extra_peak_lower_bound_bytes"] is None
    assert report_data["journal_peak_lower_bound_bytes"] is None
    assert result["status"] == "READY_FOR_R8T_EVALUATE"
    assert result["execution_allowed"] is False


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("extra_private_bytes", True),
        ("extra_private_bytes", -1),
        ("journal_private_bytes", True),
        ("journal_private_bytes", -1),
    ],
)
def test_invalid_phase_peak_values_are_unknown(field: str, value: object) -> None:
    source = _input()
    report_data = _set_phase_peaks(source, [31, 4], [43, 5])
    phase = report_data["phases"][0]
    if field == "extra_private_bytes":
        phase["observed"][field] = value
    else:
        phase[field] = value
    report_json = json.dumps(report_data, separators=(",", ":"), allow_nan=False)
    _set_report(source, report_json)

    result = prepare(source)

    assert result["status"] == "UNKNOWN"
    assert result["execution_allowed"] is False
    assert "r8t_input" not in result


def test_missing_phase_peak_summary_is_unknown() -> None:
    value = _input()
    report_data = _set_phase_peaks(value, [31, 4], [43, 5])
    del report_data["journal_peak_lower_bound_bytes"]
    report_json = json.dumps(report_data, separators=(",", ":"), allow_nan=False)
    _set_report(value, report_json)

    result = prepare(value)

    assert result["status"] == "UNKNOWN"
    assert result["execution_allowed"] is False
    assert "r8t_input" not in result
    assert "report.journal_peak_lower_bound_bytes" in cast(list[object], result["missing_evidence"])


def test_missing_phase_peak_measurement_is_unknown() -> None:
    value = _input()
    report_data = _set_phase_peaks(value, [31, 4], [43, 5])
    del report_data["phases"][0]["observed"]["extra_private_bytes"]
    report_json = json.dumps(report_data, separators=(",", ":"), allow_nan=False)
    _set_report(value, report_json)

    result = prepare(value)

    assert result["status"] == "UNKNOWN"
    assert result["execution_allowed"] is False
    assert "r8t_input" not in result
    assert "report.phases[0].observed.extra_private_bytes" in cast(
        list[object], result["missing_evidence"]
    )


@pytest.mark.parametrize(
    ("journal_bound", "expected_status"),
    [(43, "READY_FOR_R8T_EVALUATE"), (42, "UNKNOWN")],
)
def test_journal_bound_must_cover_middle_phase_peak(
    journal_bound: int, expected_status: str
) -> None:
    value = _input()
    _set_phase_peaks(value, [31, 4], [43, 5])
    value["J"]["upper_bound_bytes"] = journal_bound

    result = prepare(value)

    assert result["status"] == expected_status
    assert result["execution_allowed"] is False
    if expected_status == "UNKNOWN":
        assert "r8t_input" not in result
        assert "J.upper_bound_covers_observed_lower_bound" in cast(
            list[object], result["missing_evidence"]
        )


def test_duplicate_reservation_and_mixed_volume_are_unknown() -> None:
    reservation = {
        "code": "synthetic-reservation",
        "unspent_bytes": 100,
        "included_in_available": False,
        "window_id": _WINDOW_ID,
        "volume_id": _VOLUME_ID,
    }
    value = _input()
    value["capacity"]["active_reservations"] = [reservation, dict(reservation)]

    result = prepare(value)

    assert result["status"] == "UNKNOWN"
    assert "capacity.active_reservations.duplicate_code" in cast(
        list[object], result["missing_evidence"]
    )

    value = _input()
    value["capacity"]["volume_id"] = "synthetic-other-volume"
    result = prepare(value)
    assert result["status"] == "UNKNOWN"
    assert "capacity.volume_id" in cast(list[object], result["missing_evidence"])

    value = _input()
    value["measurement_sources"]["G"]["window_id"] = "synthetic-other-window"
    result = prepare(value)
    assert result["status"] == "UNKNOWN"
    assert "measurement_sources.G.window_id" in cast(list[object], result["missing_evidence"])


def test_mismatched_source_label_is_not_copied_to_output() -> None:
    value = _input()
    value["measurement_sources"]["D"]["source"] = "/synthetic/private/path"

    result = prepare(value)

    assert result["status"] == "UNKNOWN"
    assert "measurement_sources.D.source" in cast(list[object], result["missing_evidence"])
    assert "/synthetic/private/path" not in json.dumps(result)


def test_cli_reads_one_json_object_and_emits_planning_only_output(
    monkeypatch: Any, capsys: Any
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_input())))

    exit_code = main()

    captured = capsys.readouterr()
    assert exit_code == 0
    result = json.loads(captured.out)
    assert result["status"] == "READY_FOR_R8T_EVALUATE"
    assert result["execution_allowed"] is False
    assert "/synthetic/private/report-path" not in captured.out
