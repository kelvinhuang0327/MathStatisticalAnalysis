"""Contracts for remote focused pytest input validation and run handling."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from tools import msa_remote_pytest as remote

COMMIT = "a" * 40
REQUEST_ID = "b" * 32


def _repository(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "tests" / "unit").mkdir(parents=True)
    (root / "tests" / "unit" / "test_sample.py").write_text(
        "def test_sample():\n    assert True\n", encoding="utf-8"
    )
    return root


def _workflow_environment(target: str, options: str = "") -> dict[str, str]:
    return {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_SHA": COMMIT,
        "MSA_REMOTE_INPUT_COMMIT": COMMIT,
        "MSA_REMOTE_INPUT_TARGET": target,
        "MSA_REMOTE_INPUT_OPTIONS": options,
        "MSA_REMOTE_INPUT_REQUEST_ID": REQUEST_ID,
    }


@pytest.mark.parametrize(
    ("target", "options"),
    [
        ("tests/unit/test_sample.py;echo", ""),
        ("tests/unit/`echo`.py", ""),
        ("tests/unit/$(echo).py", ""),
        ("tests/unit/test_sample.py\nother", ""),
        ("tests/../outside.py", ""),
        ("/tmp/test_sample.py", ""),
        ("-k", ""),
        ("tests/unit/test_sample.py --rootdir=/tmp", ""),
        ("tests/unit/test_sample.py", "-p no:cacheprovider"),
        ("tests/unit/test_sample.py", "PYTHONPATH=/tmp"),
        ("", ""),
        ("outside/test_sample.py", ""),
    ],
)
def test_rejects_twelve_invalid_inputs_locally_and_in_workflow(
    tmp_path: Path, target: str, options: str
) -> None:
    root = _repository(tmp_path)
    with pytest.raises(ValueError):
        if options:
            remote.parse_option_text(options)
        else:
            remote.parse_target_text(target, root)
    with pytest.raises(ValueError):
        remote.workflow_request_from_environment(_workflow_environment(target, options), root)


def test_accepts_supported_targets_options_and_exact_workflow_commit(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    request, commit, request_id = remote.workflow_request_from_environment(
        _workflow_environment("tests/unit/test_sample.py", "-q -k 'test sample'"), root
    )

    assert request.targets == ("tests/unit/test_sample.py",)
    assert request.options == ("-q", "-k", "test sample")
    assert commit == COMMIT
    assert request_id == REQUEST_ID


def test_workflow_rejects_commit_that_does_not_match_checkout(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    environment = _workflow_environment("tests/unit/test_sample.py")
    environment["MSA_REMOTE_INPUT_COMMIT"] = "c" * 40

    with pytest.raises(ValueError, match="does not match"):
        remote.workflow_request_from_environment(environment, root)


class _GitStub:
    def __init__(
        self,
        *,
        status: str = "",
        remote_head: str = COMMIT,
        remote_newer: bool = False,
        remote_error: str = "",
    ) -> None:
        self.status = status
        self.remote_head = remote_head
        self.remote_newer = remote_newer
        self.remote_error = remote_error

    def __call__(
        self, _root: Path, arguments: Sequence[str]
    ) -> subprocess.CompletedProcess[str]:
        command = " ".join(arguments)
        if command.startswith("status "):
            return subprocess.CompletedProcess(arguments, 0, self.status, "")
        if command.startswith("rev-parse "):
            return subprocess.CompletedProcess(arguments, 0, COMMIT + "\n", "")
        if command.startswith("branch "):
            return subprocess.CompletedProcess(arguments, 0, "v2/test-branch\n", "")
        if command.startswith("ls-remote "):
            stdout = f"{self.remote_head}\trefs/heads/v2/test-branch\n" if self.remote_head else ""
            return subprocess.CompletedProcess(
                arguments, 128 if self.remote_error else 0, stdout, self.remote_error
            )
        if command.startswith("merge-base "):
            return subprocess.CompletedProcess(arguments, 0 if self.remote_newer else 1, "", "")
        raise AssertionError(f"unexpected git command: {command}")


def test_rejects_uncommitted_local_changes() -> None:
    with pytest.raises(remote.RemotePytestError, match="uncommitted") as error:
        remote.verify_local_state(Path("/synthetic/repo"), _GitStub(status=" M file.py\n"))
    assert error.value.exit_code == remote.EXIT_LOCAL_STATE


def test_rejects_local_head_that_has_not_been_pushed() -> None:
    with pytest.raises(remote.RemotePytestError, match="has not been pushed") as error:
        remote.verify_local_state(Path("/synthetic/repo"), _GitStub(remote_head=""))
    assert error.value.exit_code == remote.EXIT_LOCAL_STATE


def test_rejects_remote_branch_newer_than_local_head() -> None:
    with pytest.raises(remote.RemotePytestError, match="newer than local HEAD") as error:
        remote.verify_local_state(
            Path("/synthetic/repo"), _GitStub(remote_head="c" * 40, remote_newer=True)
        )
    assert error.value.exit_code == remote.EXIT_LOCAL_STATE


def test_network_failures_have_a_distinct_exit_code() -> None:
    assert remote.classify_gh_error("dial tcp: network is unreachable") == remote.EXIT_NETWORK
    assert remote.classify_gh_error("HTTP 403 permission denied") == remote.EXIT_GH_ERROR
    assert remote.classify_gh_error("HTTP 404 run not found") == remote.EXIT_NOT_FOUND

    with pytest.raises(remote.RemotePytestError) as error:
        remote.verify_local_state(
            Path("/synthetic/repo"), _GitStub(remote_error="Could not resolve host origin")
        )
    assert error.value.exit_code == remote.EXIT_NETWORK


def test_missing_run_has_a_distinct_exit_code() -> None:
    with pytest.raises(remote.RemotePytestError) as error:
        remote.find_run_id(
            "branch", REQUEST_ID, COMMIT, timeout_seconds=0, list_runs=lambda _branch: []
        )
    assert error.value.exit_code == remote.EXIT_NOT_FOUND


def test_cancelled_run_has_a_distinct_exit_code() -> None:
    with pytest.raises(remote.RemotePytestError) as error:
        remote.wait_for_run(
            lambda _run_id: {"status": "completed", "conclusion": "cancelled"}, "123"
        )
    assert error.value.exit_code == remote.EXIT_CANCELLED


def test_wait_timeout_has_a_distinct_exit_code() -> None:
    ticks = iter((0.0, 0.0, 2.0))
    with pytest.raises(remote.RemotePytestError) as error:
        remote.wait_for_run(
            lambda _run_id: {"status": "in_progress"},
            "123",
            timeout_seconds=1,
            poll_seconds=1,
            monotonic=lambda: next(ticks),
            sleep=lambda _seconds: None,
        )
    assert error.value.exit_code == remote.EXIT_TIMEOUT


def test_resume_only_waits_and_never_dispatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake_wait(_record: dict[str, Any], _records_dir: Path, _started: float) -> int:
        return 0

    def unexpected_dispatch(
        *, commit: str, branch: str, request: remote.PytestRequest, request_id: str
    ) -> None:
        raise AssertionError(f"unexpected trigger: {commit} {branch} {request} {request_id}")

    monkeypatch.setattr(remote, "_wait_and_report", fake_wait)
    monkeypatch.setattr(
        remote, "_dispatch_workflow", unexpected_dispatch
    )

    assert remote.resume_request(tmp_path, "123") == 0


def test_run_discovery_selects_its_request_and_commit() -> None:
    runs: list[dict[str, Any]] = [
        {
            "databaseId": 1,
            "displayTitle": "focused-pytest-other",
            "headSha": COMMIT,
            "event": "workflow_dispatch",
        },
        {
            "databaseId": 2,
            "displayTitle": f"focused-pytest-{REQUEST_ID}",
            "headSha": "c" * 40,
            "event": "workflow_dispatch",
        },
        {
            "databaseId": 3,
            "displayTitle": f"focused-pytest-{REQUEST_ID}",
            "headSha": COMMIT,
            "event": "workflow_dispatch",
        },
    ]

    match = remote.find_matching_run(runs, REQUEST_ID, COMMIT)

    assert match is not None
    assert match["databaseId"] == 3


def test_aggregates_launcher_counts_and_requires_exact_total() -> None:
    output = (
        'MSA_PYTEST_COUNTS_JSON={"selected":3,"passed":2,"failed":1,"skipped":0,'
        '"xfailed":0,"xpassed":0,"errors":0,"complete":true}\n'
    )
    result = remote.aggregate_counts(output)

    assert result == {
        "collected": 3,
        "passed": 2,
        "failed": 1,
        "skipped": 0,
        "counts_complete": True,
    }


def test_successful_workflow_requires_complete_collected_counts() -> None:
    assert remote.workflow_exit_code(0, {"counts_complete": False}) == remote.EXIT_WORKFLOW
    assert remote.workflow_exit_code(0, {"counts_complete": True}) == 0
    assert remote.workflow_exit_code(1, {"counts_complete": False}) == 1


def test_failure_probe_is_not_defined_in_normal_test_collection() -> None:
    assert os.environ.get("MSA_REMOTE_FAILURE_PROBE") != "1"
    assert "test_remote_failure_probe" not in globals()


if os.environ.get("MSA_REMOTE_FAILURE_PROBE") == "1":

    def test_remote_failure_probe() -> None:
        """A deliberately uncollected probe for remote nonzero exit handling."""

        raise AssertionError("intentional remote failure probe for RMT1")
