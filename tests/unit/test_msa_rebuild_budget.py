from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import pytest
import tools.msa_rebuild_budget as rebuild_budget

_GIB = 1 << 30


def _payload(d_bytes: int = 0, g_bytes: int = 0) -> dict[str, Any]:
    return {
        "purpose": "PLANNING_ONLY",
        "window": {"id": "window-1", "volume_id": "volume-1"},
        "measurements": {
            "D": {
                "bytes": d_bytes,
                "final": True,
                "continuous": True,
                "source": "synthetic-final-delta",
                "window_id": "window-1",
                "volume_id": "volume-1",
            },
            "G": {
                "bytes": g_bytes,
                "final": True,
                "continuous": True,
                "source": "synthetic-clone-growth",
                "window_id": "window-1",
                "volume_id": "volume-1",
            },
            "J": {
                "upper_bound_bytes": 0,
                "bound_kind": "UPPER_BOUND",
                "accounting": "ADDITIONAL",
                "overlap_known": True,
                "source": "synthetic-journal-upper-bound",
                "window_id": "window-1",
                "volume_id": "volume-1",
            },
        },
        "capacity": {
            "available_bytes": 20 * _GIB,
            "source": "synthetic-capacity-observation",
            "window_id": "window-1",
            "volume_id": "volume-1",
            "active_reservations": [],
        },
    }


def _roundtrip(payload: dict[str, Any]) -> dict[str, object]:
    return rebuild_budget.evaluate(json.loads(json.dumps(payload)))


def _run_cli(raw_input: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "tools.msa_rebuild_budget"],
        input=raw_input,
        text=True,
        capture_output=True,
        check=False,
    )


def _assert_cli_duplicate_rejected(raw_input: str) -> None:
    completed = _run_cli(raw_input)
    assert completed.returncode == 2
    assert completed.stderr == ""
    assert len(completed.stdout.splitlines()) == 1
    result = json.loads(completed.stdout)
    assert result == {
        "purpose": "PLANNING_ONLY_NOT_EXECUTION_APPROVAL",
        "status": "INVALID_INPUT",
        "execution_allowed": False,
        "missing_evidence": ["stdin.duplicate_json_key"],
    }


@pytest.mark.parametrize(
    ("combined_bytes", "expected_n"),
    [(13_215_283_987, 16), (13_215_283_988, 17)],
)
def test_planning_integer_boundary(combined_bytes: int, expected_n: int) -> None:
    payload = _payload(d_bytes=combined_bytes)
    payload["capacity"]["available_bytes"] = (expected_n + 4) * _GIB

    result = _roundtrip(payload)

    assert result["N_gib"] == expected_n
    assert result["required_bytes"] == (expected_n + 4) * _GIB
    assert result["gap_bytes"] == 0
    assert result["status"] == "CAPACITY_SUFFICIENT_FOR_PLANNING_ONLY"
    assert result["execution_allowed"] is False


def test_one_byte_short_is_reported_as_a_nonnegative_gap() -> None:
    payload = _payload()
    payload["capacity"]["available_bytes"] = 20 * _GIB - 1

    result = _roundtrip(payload)

    assert result["required_bytes"] == 20 * _GIB
    assert result["gap_bytes"] == 1
    assert result["status"] == "CAPACITY_INSUFFICIENT_FOR_PLANNING_ONLY"
    assert result["D_source"] == "synthetic-final-delta"
    assert result["G_source"] == "synthetic-clone-growth"
    assert result["J_source"] == "synthetic-journal-upper-bound"
    assert result["capacity_source"] == "synthetic-capacity-observation"


@pytest.mark.parametrize(
    ("accounting", "expected_extra"),
    [("ADDITIONAL", 7), ("INCLUDED_IN_D_OR_G", 0)],
)
def test_journal_upper_bound_is_accounted_once(accounting: str, expected_extra: int) -> None:
    payload = _payload()
    payload["measurements"]["J"]["upper_bound_bytes"] = 7
    payload["measurements"]["J"]["accounting"] = accounting
    payload["capacity"]["available_bytes"] = 20 * _GIB + expected_extra

    result = _roundtrip(payload)

    assert result["J_added_once_bytes"] == expected_extra
    assert result["required_bytes"] == 20 * _GIB + expected_extra
    assert result["gap_bytes"] == 0


@pytest.mark.parametrize("included", [True, False])
def test_active_reservation_is_subtracted_only_when_not_already_in_available(
    included: bool,
) -> None:
    payload = _payload()
    payload["capacity"]["available_bytes"] = 20 * _GIB + 100
    payload["capacity"]["active_reservations"] = [
        {
            "code": "other-task",
            "unspent_bytes": 100,
            "included_in_available": included,
            "window_id": "window-1",
            "volume_id": "volume-1",
        }
    ]

    result = _roundtrip(payload)

    assert result["reservation_subtraction_bytes"] == (0 if included else 100)
    assert result["gap_bytes"] == 0


@pytest.mark.parametrize(
    ("field", "value", "expected_missing"),
    [
        ("measurements.D.final", False, "measurements.D.final"),
        ("measurements.D.continuous", False, "measurements.D.continuous"),
        ("measurements.G.window_id", "other-window", "measurements.G.window_id"),
        ("measurements.G.volume_id", "other-volume", "measurements.G.volume_id"),
        (
            "measurements.J.bound_kind",
            "OBSERVED_LOWER_BOUND",
            "measurements.J.upper_bound_bytes",
        ),
        ("measurements.J.accounting", "UNKNOWN", "measurements.J.accounting"),
        ("measurements.J.overlap_known", False, "measurements.J.overlap_known"),
        ("capacity.window_id", "other-window", "capacity.window_id"),
        ("capacity.volume_id", "other-volume", "capacity.volume_id"),
    ],
)
def test_incomplete_or_inconsistent_window_is_unknown(
    field: str, value: object, expected_missing: str
) -> None:
    payload = _payload()
    parts = field.split(".")
    target: Any = payload
    for part in parts[:-1]:
        target = target[part]
    target[parts[-1]] = value

    result = _roundtrip(payload)

    assert result["status"] == "UNKNOWN"
    assert result["gap_bytes"] is None
    missing_evidence = result["missing_evidence"]
    assert isinstance(missing_evidence, list)
    assert expected_missing in missing_evidence
    assert result["execution_allowed"] is False


@pytest.mark.parametrize(
    ("field", "value"),
    [
        (("D", "bytes"), None),
        (("G", "bytes"), None),
        (("D", "bytes"), True),
        (("G", "bytes"), -1),
        (("J", "upper_bound_bytes"), None),
    ],
)
def test_missing_inputs_are_unknown_but_invalid_byte_values_are_rejected(
    field: tuple[str, str], value: object
) -> None:
    payload = _payload()
    payload["measurements"][field[0]][field[1]] = value

    if value is None:
        result = _roundtrip(payload)
        assert result["status"] == "UNKNOWN"
        assert result["required_bytes"] is None
        assert result["gap_bytes"] is None
    else:
        with pytest.raises(ValueError, match="nonnegative integer"):
            _roundtrip(payload)


def test_r7_stop_observation_is_not_a_final_delta() -> None:
    payload = _payload(d_bytes=7_966_138_368)
    payload["measurements"]["D"]["final"] = False
    payload["measurements"]["D"]["source"] = "r7-stop-observed-lower-bound"

    result = _roundtrip(payload)

    assert result["D_final_bytes"] is None
    assert result["N_gib"] is None
    assert result["required_bytes"] is None
    assert result["gap_bytes"] is None
    assert result["status"] == "UNKNOWN"


def test_duplicate_or_incomplete_reservation_cannot_be_counted_as_clearance() -> None:
    payload = _payload()
    reservation = {
        "code": "other-task",
        "unspent_bytes": 100,
        "included_in_available": False,
        "window_id": "window-1",
        "volume_id": "volume-1",
    }
    payload["capacity"]["active_reservations"] = [reservation, dict(reservation)]

    with pytest.raises(ValueError, match="duplicate reservation"):
        _roundtrip(payload)

    payload["capacity"]["active_reservations"] = [
        {
            "code": "other-task",
            "unspent_bytes": None,
            "included_in_available": False,
            "window_id": "window-1",
            "volume_id": "volume-1",
        }
    ]
    result = _roundtrip(payload)
    assert result["status"] == "UNKNOWN"
    assert result["effective_available_bytes"] is None
    assert result["gap_bytes"] is None


@pytest.mark.parametrize("value", [-1, True])
def test_invalid_available_and_reservation_bytes_are_rejected(value: object) -> None:
    payload = _payload()
    payload["capacity"]["available_bytes"] = value
    with pytest.raises(ValueError, match="nonnegative integer"):
        _roundtrip(payload)

    payload = _payload()
    payload["capacity"]["active_reservations"] = [
        {
            "code": "other-task",
            "unspent_bytes": value,
            "included_in_available": False,
            "window_id": "window-1",
            "volume_id": "volume-1",
        }
    ]
    with pytest.raises(ValueError, match="nonnegative integer"):
        _roundtrip(payload)


def test_cli_reads_one_json_object_and_keeps_planning_only_boundary() -> None:
    completed = _run_cli(json.dumps(_payload()))
    assert completed.returncode == 0
    result = json.loads(completed.stdout)
    assert result["purpose"] == "PLANNING_ONLY_NOT_EXECUTION_APPROVAL"
    assert result["execution_allowed"] is False
    assert result["missing_evidence"] == []


@pytest.mark.parametrize(
    "duplicate_fragment",
    [
        '"available_bytes":21474836480,"available_bytes":1',
        '"available_bytes":21474836480,"available_bytes":21474836480',
        '"available_bytes":21474836480,"available\\u005fbytes":1',
        '"purpose":"PLANNING_ONLY","purpose":"PLANNING_ONLY"',
        '"upper_bound_bytes":0,"upper_bound_bytes":1',
    ],
    ids=["conflicting-capacity", "same-capacity", "escaped-capacity", "top-level", "journal"],
)
def test_cli_rejects_duplicate_json_keys_at_first_parse(duplicate_fragment: str) -> None:
    raw_input = json.dumps(_payload(), separators=(",", ":"))
    if duplicate_fragment.startswith('"purpose"'):
        marker = '"purpose":"PLANNING_ONLY"'
    elif duplicate_fragment.startswith('"upper_bound_bytes"'):
        marker = '"upper_bound_bytes":0'
    else:
        marker = '"available_bytes":21474836480'
    before, after = duplicate_fragment.split(",", maxsplit=1)
    assert raw_input.count(marker) == 1
    raw_input = raw_input.replace(marker, f"{before},{after}", 1)

    _assert_cli_duplicate_rejected(raw_input)


def test_cli_rejects_duplicate_reservation_object_key() -> None:
    payload = _payload()
    payload["capacity"]["active_reservations"] = [
        {
            "code": "other-task",
            "unspent_bytes": 100,
            "included_in_available": False,
            "window_id": "window-1",
            "volume_id": "volume-1",
        }
    ]
    raw_input = json.dumps(payload, separators=(",", ":"))
    marker = '"code":"other-task"'
    assert raw_input.count(marker) == 1
    raw_input = raw_input.replace(marker, f'{marker},"code":"other-task"', 1)

    _assert_cli_duplicate_rejected(raw_input)
