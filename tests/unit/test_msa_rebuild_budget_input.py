from __future__ import annotations

import hashlib
import io
import json
import sys
from typing import Any, cast

from tools.msa_rebuild_budget_input import main, prepare

_WINDOW_ID = "synthetic-window-1"
_VOLUME_ID = "synthetic-volume-1"


def _phase(
    time_ns: int,
    *,
    delta_bytes: int | None,
    growth_bytes: int,
    delta_status: str,
    clone_status: str = "CONTINUOUS",
) -> dict[str, object]:
    return {
        "sample": {
            "phase": f"synthetic-{time_ns}",
            "time_ns": time_ns,
            "files": [{"path": "/synthetic/private/report-path", "roles": ["delta"]}],
        },
        "observed": {
            "delta_bytes": delta_bytes,
            "clone_private_bytes": 200 + growth_bytes,
            "clone_growth_bytes": growth_bytes,
            "extra_private_bytes": 5,
            "total_bytes": None,
        },
        "primary_continuity": [
            {"role": "delta", "status": delta_status},
            {"role": "clone", "status": clone_status},
        ],
    }


def _sealed_report(
    *,
    initial_delta_absent: bool = False,
    final_delta: int | None = 100,
    final_growth: int = 50,
    continuity: str = "CONTINUOUS",
    extra_lower_bound: int | None = 5,
    journal_lower_bound: int | None = 5,
    reverse_time: bool = False,
    observed_peak: int | None = 155,
) -> tuple[str, str]:
    first_time, last_time = (20, 10) if reverse_time else (10, 20)
    first_delta = None if initial_delta_absent else 50
    first_status = "INITIAL_DELTA_ABSENT_ALLOWED" if initial_delta_absent else "CONTINUOUS"
    last_status = "CONTINUOUS_AFTER_INITIAL_ABSENCE" if initial_delta_absent else continuity
    data: dict[str, object] = {
        "phases": [
            _phase(first_time, delta_bytes=first_delta, growth_bytes=0, delta_status=first_status),
            _phase(
                last_time,
                delta_bytes=final_delta,
                growth_bytes=final_growth,
                delta_status=last_status,
            ),
        ],
        "observed_peak_lower_bound_bytes": observed_peak,
        "extra_peak_lower_bound_bytes": extra_lower_bound,
        "journal_peak_lower_bound_bytes": journal_lower_bound,
        "final_delta_bytes": final_delta,
        "n_gib": 16,
        "n_plus_4_gib": 20,
        "startup": "UNKNOWN",
    }
    report_json = json.dumps(data, separators=(",", ":"), allow_nan=False)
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
    assert "report.phases[1].primary_continuity.delta.continuous" in cast(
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
    assert "report.phases[0].primary_continuity.delta.continuous" in cast(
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
