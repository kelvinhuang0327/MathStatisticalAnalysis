from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import tools.backend_test_durations as durations


def _without_inherited_duration_plugin(env: dict[str, str]) -> None:
    configured = env.get("PYTEST_PLUGINS")
    if configured is None:
        return
    plugins = [item.strip() for item in configured.split(",") if item.strip()]
    remaining = [item for item in plugins if item != "tools.backend_test_durations"]
    if remaining:
        env["PYTEST_PLUGINS"] = ",".join(remaining)
    else:
        env.pop("PYTEST_PLUGINS", None)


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


def _run_real_pytest_case(
    tmp_path: Path, name: str, fixture_source: str, test_source: str
) -> tuple[int, dict[str, Any]]:
    case_root = tmp_path / name
    case_root.mkdir()
    test_dir = case_root / "tests" / "unit"
    test_dir.mkdir(parents=True)
    (case_root / "conftest.py").write_text(
        "from tools.backend_test_durations import BackendTestDurations\n"
        "def pytest_configure(config):\n"
        "    config.pluginmanager.register(BackendTestDurations(), 'duration-test')\n",
        encoding="utf-8",
    )
    (test_dir / "test_case.py").write_text(fixture_source + "\n" + test_source, encoding="utf-8")
    env = os.environ.copy()
    repo_root = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = os.pathsep.join(
        value for value in (repo_root, env.get("PYTHONPATH", "")) if value
    )
    _without_inherited_duration_plugin(env)
    env["MSA_BACKEND_TEST_SHARD"] = "shard-1"
    completed = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            f"--basetemp={tmp_path / (name + '-base')}",
            "tests/unit/test_case.py",
        ],
        cwd=case_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    prefix = "MSA_BACKEND_TEST_DURATION_JSON="
    records = [
        line[len(prefix) :] for line in completed.stdout.splitlines() if line.startswith(prefix)
    ]
    assert len(records) == 1, (
        f"expected one safe summary, got {completed.stdout!r} {completed.stderr!r}"
    )
    return completed.returncode, cast(dict[str, Any], json.loads(records[0]))


def test_child_environment_removes_only_inherited_duration_plugin() -> None:
    env = {
        "PYTEST_PLUGINS": " pytester, tools.backend_test_durations, another_plugin ",
        "PRESERVED_SETTING": "yes",
    }

    _without_inherited_duration_plugin(env)

    assert env["PYTEST_PLUGINS"] == "pytester,another_plugin"
    assert env["PRESERVED_SETTING"] == "yes"


def test_child_environment_removes_empty_plugin_list() -> None:
    env = {"PYTEST_PLUGINS": "tools.backend_test_durations"}

    _without_inherited_duration_plugin(env)

    assert "PYTEST_PLUGINS" not in env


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


def test_duration_summary_accepts_the_sixth_configured_shard() -> None:
    summary = durations.build_summary(
        [_event("setup"), _event("call", 1.5), _event("teardown", 0.5)],
        shard="shard-6",
        exit_code=0,
    )

    assert summary["complete"] is True
    assert summary["shard"] == "shard-6"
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


def test_skipped_setup_call_is_complete_when_all_missing_phases_are_explained() -> None:
    summary = durations.build_summary(
        [_event("setup", outcome="skipped"), _event("teardown", outcome="passed")],
        shard="shard-1",
        exit_code=0,
    )

    assert summary["missing_phase_count"] == 1
    assert _reason_counts(summary) == {
        "setup_skipped_call_missing": 1,
        "setup_failed_call_missing": 0,
        "unexplained": 0,
    }
    assert summary["complete"] is True
    assert summary["files"][0]["complete"] is True


@pytest.mark.parametrize(
    ("setup_outcome", "expected_reason"),
    [
        ("failed", "setup_failed_call_missing"),
        ("passed", "unexplained"),
    ],
)
def test_failed_or_unexplained_missing_call_remains_incomplete(
    setup_outcome: str, expected_reason: str
) -> None:
    summary = durations.build_summary(
        [_event("setup", outcome=setup_outcome), _event("teardown", outcome="passed")],
        shard="shard-1",
        exit_code=0,
    )

    assert summary["missing_phase_count"] == 1
    assert _reason_counts(summary)[expected_reason] == 1
    assert summary["complete"] is False
    assert summary["files"][0]["complete"] is False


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
        _event("teardown", outcome="failed"),
        _event("mystery", outcome="skipped"),
    ],
    ids=["duplicate-setup", "failed-teardown", "unknown-phase"],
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


def test_real_pytest_setup_skip_failure_and_pass_emit_expected_phase_reasons(
    tmp_path: Path,
) -> None:
    skip_exit, skipped = _run_real_pytest_case(
        tmp_path,
        "setup-skip",
        "import pytest\n"
        "@pytest.fixture(autouse=True)\n"
        "def gate():\n"
        "    pytest.skip('synthetic skip')",
        "def test_case():\n    pass",
    )
    failed_exit, failed = _run_real_pytest_case(
        tmp_path,
        "setup-failed",
        "import pytest\n"
        "@pytest.fixture(autouse=True)\n"
        "def gate():\n"
        "    raise RuntimeError('synthetic setup failure')",
        "def test_case():\n    pass",
    )
    passed_exit, passed = _run_real_pytest_case(
        tmp_path,
        "normal-pass",
        "",
        "def test_case():\n    assert True",
    )

    observed = json.dumps(
        {
            "skip": [skip_exit, skipped["missing_phase_reason_counts"]],
            "failed": [failed_exit, failed["missing_phase_reason_counts"]],
            "passed": [passed_exit, passed["complete"]],
        },
        sort_keys=True,
    )
    assert skip_exit == 0, observed
    assert failed_exit == 1, observed
    assert passed_exit == 0, observed
    assert skipped["pytest_exit_code"] == 0, observed
    assert failed["pytest_exit_code"] == 1, observed
    assert passed["pytest_exit_code"] == 0, observed
    assert skipped["missing_phase_reason_counts"]["setup_skipped_call_missing"] == 1, observed
    assert failed["missing_phase_reason_counts"]["setup_failed_call_missing"] == 1, observed
    assert passed["complete"] is True, observed


def test_duplicate_teardown_reports_do_not_prove_a_setup_skip() -> None:
    summary = durations.build_summary(
        [
            _event("setup", outcome="skipped"),
            _event("teardown", outcome="passed"),
            _event("teardown", outcome="passed"),
        ],
        shard="shard-1",
        exit_code=0,
    )

    assert summary["missing_phase_reason_counts"]["setup_skipped_call_missing"] == 0
    assert summary["missing_phase_reason_counts"]["unexplained"] == 1


def test_real_setup_skip_with_successful_teardown_only_classifies_missing_call(
    tmp_path: Path,
) -> None:
    exit_code, summary = _run_real_pytest_case(
        tmp_path,
        "setup-skip-with-teardown",
        "import pytest\n"
        "@pytest.fixture(autouse=True)\n"
        "def gate():\n"
        "    pytest.skip('synthetic skip')",
        "def test_case():\n    pass",
    )

    assert exit_code == 0
    assert summary["missing_phase_count"] == 1
    assert summary["missing_phase_counts_by_phase"] == {
        "setup": 0,
        "call": 1,
        "teardown": 0,
    }
    assert summary["missing_phase_reason_counts"] == {
        "setup_skipped_call_missing": 1,
        "setup_failed_call_missing": 0,
        "unexplained": 0,
    }


@pytest.mark.parametrize("outcome", ["skipped", "failed"])
def test_reversed_teardown_and_setup_reports_do_not_classify_missing_call(
    outcome: str,
) -> None:
    summary = durations.build_summary(
        [
            _event("teardown", outcome="passed"),
            _event("setup", outcome=outcome),
        ],
        shard="shard-1",
        exit_code=0 if outcome == "skipped" else 1,
    )

    assert summary["missing_phase_count"] == 1
    assert summary["missing_phase_counts_by_phase"] == {
        "setup": 0,
        "call": 1,
        "teardown": 0,
    }
    assert _reason_counts(summary) == {
        "setup_skipped_call_missing": 0,
        "setup_failed_call_missing": 0,
        "unexplained": 1,
    }


@pytest.mark.parametrize(
    ("outcome", "classified_reason"),
    [
        ("skipped", "setup_skipped_call_missing"),
        ("failed", "setup_failed_call_missing"),
    ],
)
def test_setup_then_one_successful_teardown_classifies_only_missing_call(
    outcome: str, classified_reason: str
) -> None:
    summary = durations.build_summary(
        [
            _event("setup", outcome=outcome),
            _event("teardown", outcome="passed"),
        ],
        shard="shard-1",
        exit_code=0 if outcome == "skipped" else 1,
    )

    assert summary["missing_phase_count"] == 1
    assert summary["missing_phase_counts_by_phase"] == {
        "setup": 0,
        "call": 1,
        "teardown": 0,
    }
    assert _reason_counts(summary) == {
        "setup_skipped_call_missing": int(classified_reason == "setup_skipped_call_missing"),
        "setup_failed_call_missing": int(classified_reason == "setup_failed_call_missing"),
        "unexplained": 0,
    }


def test_interleaved_nodes_keep_each_nodes_original_phase_order() -> None:
    reversed_node = "tests/unit/test_order.py::test_reversed"
    valid_node = "tests/unit/test_order.py::test_valid"
    summary = durations.build_summary(
        [
            _event("teardown", outcome="passed", node_id=reversed_node),
            _event("setup", outcome="failed", node_id=valid_node),
            _event("setup", outcome="skipped", node_id=reversed_node),
            _event("teardown", outcome="passed", node_id=valid_node),
        ],
        shard="shard-1",
        exit_code=1,
    )

    assert summary["missing_phase_count"] == 2
    assert summary["missing_phase_reason_counts"] == {
        "setup_skipped_call_missing": 0,
        "setup_failed_call_missing": 1,
        "unexplained": 1,
    }
