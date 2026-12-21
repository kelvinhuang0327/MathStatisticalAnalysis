from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest
import tools.backend_test_durations as durations


def _event(
    phase: str,
    seconds: object = 0.25,
    *,
    outcome: str | None = None,
    node_id: str = "tests/unit/test_example.py::test_case",
) -> durations.TimingEvent:
    return durations.TimingEvent(node_id, phase, seconds, outcome)


def _reason_counts(summary: dict[str, Any]) -> dict[str, int]:
    counts: object = summary["missing_phase_reason_counts"]
    assert isinstance(counts, dict)
    return cast(dict[str, int], counts)


def test_all_three_phases_remain_complete_and_report_missing_counts_as_zero() -> None:
    summary = durations.build_summary(
        [_event("setup"), _event("call", 1.5), _event("teardown", 0.5)],
        shard="shard-2",
        exit_code=0,
    )

    assert summary["complete"] is True
    assert summary["missing_phase_count"] == 0
    assert summary["missing_phase_counts_by_phase"] == {
        "setup": 0,
        "call": 0,
        "teardown": 0,
    }
    assert summary["missing_phase_reason_counts"] == {
        "setup_skipped_call_missing": 0,
        "setup_failed_call_missing": 0,
        "unexplained": 0,
    }
    assert summary["files"][0]["observed_total_seconds"] == 2.25


@pytest.mark.parametrize(
    ("outcome", "classified_reason"),
    [
        ("skipped", "setup_skipped_call_missing"),
        ("failed", "setup_failed_call_missing"),
    ],
)
def test_setup_outcome_classifies_only_the_missing_call_phase(
    outcome: str, classified_reason: str
) -> None:
    summary = durations.build_summary(
        [_event("setup", outcome=outcome)], shard="shard-1", exit_code=0
    )

    assert summary["missing_phase_count"] == 2
    assert summary["missing_phase_counts_by_phase"] == {
        "setup": 0,
        "call": 1,
        "teardown": 1,
    }
    assert _reason_counts(summary) == {
        "setup_skipped_call_missing": int(classified_reason == "setup_skipped_call_missing"),
        "setup_failed_call_missing": int(classified_reason == "setup_failed_call_missing"),
        "unexplained": 1,
    }
    assert sum(_reason_counts(summary).values()) == summary["missing_phase_count"]


def test_missing_call_after_successful_setup_is_unexplained() -> None:
    summary = durations.build_summary(
        [_event("setup", outcome="passed")], shard="shard-1", exit_code=0
    )

    assert _reason_counts(summary) == {
        "setup_skipped_call_missing": 0,
        "setup_failed_call_missing": 0,
        "unexplained": 2,
    }


def test_missing_teardown_is_unexplained() -> None:
    summary = durations.build_summary(
        [_event("setup", outcome="passed"), _event("call", outcome="passed")],
        shard="shard-1",
        exit_code=0,
    )

    assert summary["missing_phase_counts_by_phase"] == {
        "setup": 0,
        "call": 0,
        "teardown": 1,
    }
    assert _reason_counts(summary)["unexplained"] == 1


@pytest.mark.parametrize(
    "extra_event",
    [
        _event("setup", outcome="passed"),
        _event("teardown", outcome="passed"),
        _event("mystery", outcome="skipped"),
    ],
    ids=["duplicate-setup", "contradictory-teardown", "unknown-phase"],
)
def test_duplicate_conflicting_or_unknown_reports_do_not_prove_a_setup_skip(
    extra_event: durations.TimingEvent,
) -> None:
    summary = durations.build_summary(
        [_event("setup", outcome="skipped"), extra_event],
        shard="shard-1",
        exit_code=0,
    )

    assert summary["missing_phase_reason_counts"]["setup_skipped_call_missing"] == 0
    assert sum(_reason_counts(summary).values()) == summary["missing_phase_count"]
    assert summary["complete"] is False


def test_legacy_three_argument_timing_event_has_no_inferred_outcome() -> None:
    legacy_event = durations.TimingEvent("tests/unit/test_old.py::test_case", "setup", 0.5)
    summary = durations.build_summary([legacy_event], shard="shard-1", exit_code=0)

    assert legacy_event.outcome is None
    assert summary["missing_phase_reason_counts"]["setup_skipped_call_missing"] == 0
    assert summary["missing_phase_reason_counts"]["setup_failed_call_missing"] == 0
    assert summary["missing_phase_reason_counts"]["unexplained"] == 2


def test_unknown_file_and_invalid_seconds_are_counted_without_emitting_identifiers() -> None:
    private_node_id = "/Users/private/test_secret.py::test_case[private-value]"
    summary = durations.build_summary(
        [
            _event("setup", -0.1, node_id="tests/unit/test_invalid.py::negative"),
            _event("call", float("nan"), node_id="tests/unit/test_invalid.py::nan"),
            _event("teardown", float("inf"), node_id="tests/unit/test_invalid.py::infinite"),
            _event("call", 1.0, node_id=private_node_id),
        ],
        shard="shard-1",
        exit_code=4,
    )
    encoded = json.dumps(summary, ensure_ascii=True)

    assert summary["invalid_report_count"] == 3
    assert summary["unknown_file_report_count"] == 1
    assert summary["complete"] is False
    assert summary["pytest_exit_code"] == 4
    assert private_node_id not in encoded
    assert "test_secret.py" not in encoded
    assert "private-value" not in encoded
    assert "/Users/private" not in encoded


def test_invalid_setup_timing_does_not_support_a_skipped_call_reason() -> None:
    summary = durations.build_summary(
        [_event("setup", float("nan"), outcome="skipped")],
        shard="shard-1",
        exit_code=0,
    )

    assert summary["invalid_report_count"] == 1
    assert summary["missing_phase_reason_counts"]["setup_skipped_call_missing"] == 0
    assert summary["missing_phase_reason_counts"]["unexplained"] == 3


def test_empty_events_keep_existing_incomplete_empty_summary() -> None:
    summary = durations.build_summary([], shard="shard-1", exit_code=0)

    assert summary["complete"] is False
    assert summary["files"] == []
    assert summary["missing_phase_count"] == 0
    assert summary["missing_phase_reason_counts"] == {
        "setup_skipped_call_missing": 0,
        "setup_failed_call_missing": 0,
        "unexplained": 0,
    }


def test_plugin_hook_emits_one_private_safe_line_and_preserves_exit_code(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = durations.BackendTestDurations()
    monkeypatch.setenv("MSA_BACKEND_TEST_SHARD", "shard-5")
    plugin.pytest_runtest_logreport(
        SimpleNamespace(
            nodeid="tests/unit/test_hidden.py::test_case[secret-param]",
            when="setup",
            duration=0.75,
            outcome="skipped",
            longrepr="SECRET FAILURE DETAILS",
        )
    )
    plugin.pytest_runtest_logreport(
        SimpleNamespace(
            nodeid="tests/unit/test_hidden.py::test_failed_setup",
            when="setup",
            duration=0.25,
            outcome="failed",
            longrepr="ANOTHER PRIVATE DETAIL",
        )
    )

    plugin.pytest_terminal_summary(SimpleNamespace(), 17, SimpleNamespace())
    output = capsys.readouterr().out
    lines = output.splitlines()

    assert len(lines) == 1
    prefix = "MSA_BACKEND_TEST_DURATION_JSON="
    assert lines[0].startswith(prefix)
    payload = json.loads(lines[0][len(prefix) :])
    assert payload["pytest_exit_code"] == 17
    assert payload["missing_phase_count"] == sum(payload["missing_phase_reason_counts"].values())
    assert payload["missing_phase_reason_counts"] == {
        "setup_skipped_call_missing": 1,
        "setup_failed_call_missing": 1,
        "unexplained": 2,
    }
    assert "test_hidden.py::" not in output
    assert "secret-param" not in output
    assert "SECRET FAILURE DETAILS" not in output
    assert "ANOTHER PRIVATE DETAIL" not in output
    assert "/Users/" not in output
