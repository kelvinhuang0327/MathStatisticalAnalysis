from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tools import msa_ci_shard_gate as gate
from tools import msa_shard_evidence as evidence
from tools.backend_shard_config import SHARD_COUNT, SHARD_IDS

RUN_ID = 123456789
RUN_ATTEMPT = 2
TEST_SHA = "a" * 40
SHARD_COUNTS = {shard: index + 1 for index, shard in enumerate(SHARD_IDS)}
CERTIFICATE_COUNTS = {
    "tests/unit/test_certificate_a.py": 2,
    "tests/unit/test_certificate_b.py": 3,
}


def _node_ids_sha256(node_ids: list[str]) -> str:
    return hashlib.sha256("\0".join(sorted(node_ids)).encode("utf-8")).hexdigest()


def _manifest() -> dict[str, Any]:
    shards = [
        {
            "shard": shard,
            "collected_node_count": count,
            "collected_node_ids_sha256": _node_ids_sha256(
                [f"tests/unit/{shard}.py::test_{index}" for index in range(count)]
            ),
        }
        for shard, count in SHARD_COUNTS.items()
    ]
    certificates = [
        {
            "test_file": path,
            "collected_node_count": count,
            "collected_node_ids_sha256": _node_ids_sha256(
                [f"{path}::test_{index}" for index in range(count)]
            ),
        }
        for path, count in CERTIFICATE_COUNTS.items()
    ]
    return {
        "schema_version": 1,
        "collected_node_count": sum(SHARD_COUNTS.values()) + sum(CERTIFICATE_COUNTS.values()),
        "certificate_node_count": sum(CERTIFICATE_COUNTS.values()),
        "certificate_files": certificates,
        "shards": shards,
    }


def _count_record(
    *,
    group_key: str,
    count: int,
    digest: str,
    certificate: bool,
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": "pytest_hooks",
        "group_index": 0,
        "group_count": 1,
        "group_key": group_key,
        "certificate_group": certificate,
        "exit_code": 0,
        "collected": count,
        "collected_node_count": count,
        "collected_node_ids_sha256": digest,
        "selected": count,
        "started": count,
        "completed": count,
        "passed": count,
        "failed": 0,
        "skipped": 0,
        "errors": 0,
        "collection_errors": 0,
        "xfailed": 0,
        "xpassed": 0,
        "complete": True,
        "incomplete_reasons": [],
    }


def _shard_log(
    shard: str,
    *,
    run_attempt: int = RUN_ATTEMPT,
    include_wrapper: bool = True,
    pr_head_sha: str | None = None,
) -> str:
    count = SHARD_COUNTS[shard]
    node_ids = [f"tests/unit/{shard}.py::test_{index}" for index in range(count)]
    job_key = f"backend-{shard}"
    wrapper: dict[str, Any] = {
        "schema_version": 1,
        "source": evidence.WRAPPER_SOURCE,
        "status": "READY",
        "execution_id": f"{RUN_ID}:{run_attempt}:{shard}:{job_key}",
        "run_id": RUN_ID,
        "run_attempt": run_attempt,
        "job_key": job_key,
        "job_id": None,
        "shard": shard,
        "return_code": 0,
        "test_sha": TEST_SHA,
        "pr_head_sha": pr_head_sha,
        "pr_head_status": "PRESENT" if pr_head_sha is not None else "NOT_PULL_REQUEST",
        "missing_fields": [],
    }
    count_record = _count_record(
        group_key=shard,
        count=count,
        digest=_node_ids_sha256(node_ids),
        certificate=False,
    )
    duration = {
        "schema_version": 1,
        "source": "pytest_runtest_logreport",
        "shard": shard,
        "pytest_exit_code": 0,
        "complete": True,
        "missing_phase_count": 0,
        "missing_phase_reason_counts": {
            "setup_skipped_call_missing": 0,
            "setup_failed_call_missing": 0,
            "unexplained": 0,
        },
        "invalid_report_count": 0,
        "unknown_file_report_count": 0,
    }
    lines = [
        evidence.COUNT_PREFIX + json.dumps(count_record, sort_keys=True, separators=(",", ":")),
        evidence.DURATION_PREFIX + json.dumps(duration, sort_keys=True, separators=(",", ":")),
    ]
    if include_wrapper:
        lines.append(
            evidence.WRAPPER_PREFIX + json.dumps(wrapper, sort_keys=True, separators=(",", ":"))
        )
    return "\n".join(lines)


def _jobs(*, job_head_sha: str = TEST_SHA) -> dict[str, Any]:
    names = ["backend-integrity", "backend-certificates", *gate.SHARD_JOBS]
    return {
        "total_count": len(names),
        "jobs": [
            {
                "id": RUN_ID + index,
                "run_id": RUN_ID,
                "head_sha": job_head_sha,
                "name": name,
                "status": "completed",
                "conclusion": "success",
            }
            for index, name in enumerate(names)
        ],
    }


def _logs(*, pr_head_sha: str | None = None) -> dict[str, str]:
    manifest = _manifest()
    integrity = "\n".join(
        [
            "SHARD_INTEGRITY=PASS",
            gate.MANIFEST_PREFIX + json.dumps(manifest, sort_keys=True, separators=(",", ":")),
        ]
    )
    certificates: list[str] = []
    for path, count in CERTIFICATE_COUNTS.items():
        node_ids = [f"{path}::test_{index}" for index in range(count)]
        record = _count_record(
            group_key=f"certificate:{path}",
            count=count,
            digest=_node_ids_sha256(node_ids),
            certificate=True,
        )
        certificates.append(
            gate.COUNT_PREFIX + json.dumps(record, sort_keys=True, separators=(",", ":"))
        )
    return {
        "backend-integrity": integrity,
        "backend-certificates": "\n".join(certificates),
        **{
            f"backend-{shard}": _shard_log(shard, pr_head_sha=pr_head_sha)
            for shard in SHARD_COUNTS
        },
    }


def _evaluate(
    logs: dict[str, str] | None = None,
    read_errors: dict[str, str] | None = None,
    *,
    job_head_sha: str = TEST_SHA,
    pr_head_sha: str | None = None,
) -> tuple[int, list[str]]:
    return gate.evaluate_gate(
        _jobs(job_head_sha=job_head_sha),
        logs if logs is not None else _logs(pr_head_sha=pr_head_sha),
        read_errors if read_errors is not None else {},
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        test_sha=TEST_SHA,
        pr_head_sha=pr_head_sha,
    )


def test_five_shards_pass_and_reconcile_certificates_to_check_total() -> None:
    exit_code, output = _evaluate()

    assert exit_code == 0
    passed_shards = sum(
        line.startswith("SHARD_EVIDENCE=shard-") and "STATUS=PASS" in line for line in output
    )
    assert passed_shards == SHARD_COUNT
    assert any(
        line.startswith("BACKEND_NODE_RECONCILIATION=PASS SHARDS=") for line in output
    )
    assert output[-1] == "CI_SHARD_EVIDENCE_GATE=PASS"


def test_pull_request_jobs_bind_pr_head_separately_from_merge_test_sha() -> None:
    pr_head_sha = "b" * 40

    exit_code, output = _evaluate(job_head_sha=pr_head_sha, pr_head_sha=pr_head_sha)

    assert exit_code == 0, output
    assert output[-1] == "CI_SHARD_EVIDENCE_GATE=PASS"


def test_shard_with_one_fewer_collected_node_fails_named_shard() -> None:
    logs = _logs()
    shard = "shard-3"
    node_ids = [f"tests/unit/{shard}.py::test_{index}" for index in range(SHARD_COUNTS[shard] - 1)]
    record = _count_record(
        group_key=shard,
        count=SHARD_COUNTS[shard] - 1,
        digest=_node_ids_sha256(node_ids),
        certificate=False,
    )
    lines = logs[f"backend-{shard}"].splitlines()
    lines[0] = gate.COUNT_PREFIX + json.dumps(record, sort_keys=True, separators=(",", ":"))
    logs[f"backend-{shard}"] = "\n".join(lines)

    exit_code, output = _evaluate(logs)

    assert exit_code == 1
    assert any(
        "SHARD_EVIDENCE=shard-3 STATUS=FAIL" in line
        and "collected_count_mismatch" in line
        for line in output
    )


def test_same_count_with_different_collected_node_ids_fails_named_shard() -> None:
    logs = _logs()
    shard = "shard-1"
    count_record = _count_record(
        group_key=shard,
        count=SHARD_COUNTS[shard],
        digest="f" * 64,
        certificate=False,
    )
    lines = logs[f"backend-{shard}"].splitlines()
    lines[0] = gate.COUNT_PREFIX + json.dumps(count_record, sort_keys=True, separators=(",", ":"))
    logs[f"backend-{shard}"] = "\n".join(lines)

    exit_code, output = _evaluate(logs)

    assert exit_code == 1
    assert any(
        "SHARD_EVIDENCE=shard-1 STATUS=FAIL" in line
        and "collected_node_ids_sha256_mismatch" in line
        for line in output
    )


def test_missing_shard_wrapper_fails_with_evidence_reason() -> None:
    logs = _logs()
    logs["backend-shard-4"] = _shard_log("shard-4", include_wrapper=False)

    exit_code, output = _evaluate(logs)

    assert exit_code == 1
    assert any(
        "SHARD_EVIDENCE=shard-4 STATUS=FAIL" in line
        and "wrapper_record_missing_or_duplicate" in line
        for line in output
    )


def test_wrong_run_attempt_fails_shard_identity_check() -> None:
    logs = _logs()
    logs["backend-shard-2"] = _shard_log("shard-2", run_attempt=RUN_ATTEMPT + 1)

    exit_code, output = _evaluate(logs)

    assert exit_code == 1
    assert any(
        "SHARD_EVIDENCE=shard-2 STATUS=FAIL" in line
        and "identity_mismatch:run_attempt" in line
        for line in output
    )


def test_failed_evidence_read_fails_closed_for_named_shard() -> None:
    logs = _logs()
    shard = SHARD_IDS[-1]
    job_name = f"backend-{shard}"
    logs.pop(job_name)

    exit_code, output = _evaluate(logs, {job_name: "HTTP 403"})

    assert exit_code == 1
    assert f"::error::SHARD_EVIDENCE={shard} STATUS=FAIL REASON=evidence_read_failed" in output


def test_gh_job_log_columns_are_removed_before_evidence_parsing() -> None:
    raw_log = (
        "backend-shard-1\tRun tests\t2026-12-22T03:21:22.884Z ordinary log\n"
        "backend-shard-1\tRun tests\t2026-12-22T03:21:23.000Z MSA_SHARD_WRAPPER_JSON={}"
    )

    normalized = gate.normalize_gh_run_log(raw_log, "backend-shard-1")

    assert normalized == (
        "2026-12-22T03:21:22.884Z ordinary log\n"
        "2026-12-22T03:21:23.000Z MSA_SHARD_WRAPPER_JSON={}"
    )


def test_rest_job_log_lines_are_preserved_for_evidence_parsing() -> None:
    raw_log = "2026-12-22T03:21:23.000Z MSA_SHARD_WRAPPER_JSON={}"

    normalized = gate.normalize_gh_run_log(raw_log, "backend-shard-1")

    assert normalized == raw_log


def test_job_log_reader_retries_a_transient_not_found_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = iter(
        [
            gate.subprocess.CompletedProcess([], 1, "", "HTTP 404: Not Found"),
            gate.subprocess.CompletedProcess([], 0, "available job log", ""),
        ]
    )
    calls: list[list[str]] = []

    def fake_run(command: list[str]) -> gate.subprocess.CompletedProcess[str]:
        calls.append(command.copy())
        return next(responses)

    def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(gate, "_run", fake_run)
    monkeypatch.setattr(gate.time, "sleep", no_sleep)

    log_text, error = gate.read_job_log("owner/repository", 123)

    assert log_text == "available job log"
    assert error is None
    assert len(calls) == 2
    assert "--allow-escape-sequences" in calls[0]


def test_job_log_reader_falls_back_for_an_older_gh_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = iter(
        [
            gate.subprocess.CompletedProcess(
                [], 1, "", "unknown flag: --allow-escape-sequences"
            ),
            gate.subprocess.CompletedProcess([], 0, "available job log", ""),
        ]
    )
    calls: list[list[str]] = []

    def fake_run(command: list[str]) -> gate.subprocess.CompletedProcess[str]:
        calls.append(command.copy())
        return next(responses)

    monkeypatch.setattr(gate, "_run", fake_run)

    log_text, error = gate.read_job_log("owner/repository", 123)

    assert log_text == "available job log"
    assert error is None
    assert "--allow-escape-sequences" in calls[0]
    assert "--allow-escape-sequences" not in calls[1]


def test_job_log_reader_exhausts_retries_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def fake_run(_command: list[str]) -> gate.subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return gate.subprocess.CompletedProcess([], 1, "", "HTTP 503: Service Unavailable")

    def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(gate, "_run", fake_run)
    monkeypatch.setattr(gate.time, "sleep", no_sleep)

    log_text, error = gate.read_job_log("owner/repository", 123)

    assert log_text is None
    assert error == "log_read_http_503"
    assert calls == gate.LOG_READ_ATTEMPTS


def test_job_log_reader_sanitizes_non_transient_error_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(_command: list[str]) -> gate.subprocess.CompletedProcess[str]:
        return gate.subprocess.CompletedProcess(
            [], 1, "", "gh: access denied (https://example.test/logs?token=secret)"
        )

    monkeypatch.setattr(gate, "_run", fake_run)

    log_text, error = gate.read_job_log("owner/repository", 123)

    assert log_text is None
    assert error is not None
    assert "access denied" in error
    assert "<url>" in error
    assert "secret" not in error


def test_pytest_count_plugin_emits_collected_node_set_fingerprint(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tools import msa_pytest_counts

    item_a = SimpleNamespace(nodeid="tests/unit/test_case.py::test_a")
    item_b = SimpleNamespace(nodeid="tests/unit/test_case.py::test_b")
    plugin = msa_pytest_counts.MsaPytestCounts()
    plugin.pytest_deselected([cast(pytest.Item, item_b)])
    plugin.pytest_collection_finish(cast(pytest.Session, SimpleNamespace(items=[item_a])))
    plugin.pytest_sessionfinish(cast(pytest.Session, SimpleNamespace()), 0)

    records = [
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith(gate.COUNT_PREFIX)
    ]
    payload = json.loads(records[0][len(gate.COUNT_PREFIX) :])
    assert payload["collected"] == 2
    assert payload["collected_node_count"] == 2
    assert payload["collected_node_ids_sha256"] == _node_ids_sha256(
        [item_a.nodeid, item_b.nodeid]
    )
