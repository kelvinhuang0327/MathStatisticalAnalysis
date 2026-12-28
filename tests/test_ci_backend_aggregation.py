from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from tools.backend_shard_config import SHARD_COUNT, SHARD_IDS

REPO_ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
CI_SHARD_GATE = REPO_ROOT / "tools" / "msa_ci_shard_gate.py"
ACCEPTANCE_TITLE_WORKFLOW = (
    REPO_ROOT / ".github" / "workflows" / "acceptance-title.yml"
)


def _backend_job() -> str:
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    start = workflow.index("\n  backend:\n")
    end = workflow.index("\n  frontend:\n", start)
    return workflow[start:end]


def _backend_aggregation_script() -> str:
    lines = CI_WORKFLOW.read_text(encoding="utf-8").splitlines()
    step_start = lines.index(
        "      - name: Require every backend dependency to succeed"
    )
    run_start = lines.index("        run: |", step_start)
    body_indent = len(lines[run_start + 1]) - len(lines[run_start + 1].lstrip())
    script: list[str] = []
    for line in lines[run_start + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) < body_indent:
            break
        script.append(line[body_indent:] if line.strip() else "")
    return "\n".join(script)


@pytest.mark.parametrize(
    ("dependency_result", "expected_returncode"),
    [("success", 0), ("failure", 1), ("cancelled", 1),
     ("skipped", 1), ("timed_out", 1), ("", 1)],
)
def test_backend_aggregation_requires_every_dependency_to_succeed(
    dependency_result: str, expected_returncode: int,
) -> None:
    env = {
        "INTEGRITY_RESULT": "success",
        "LINT_RESULT": "success",
        "CERTIFICATE_RESULT": "success",
        **{f"SHARD_{shard}_RESULT": "success" for shard in range(1, SHARD_COUNT + 1)},
    }
    env["SHARD_6_RESULT"] = dependency_result
    result = subprocess.run(
        ["bash", "-c", _backend_aggregation_script()],
        check=False, capture_output=True, env=env, text=True,
    )
    assert result.returncode == expected_returncode


def test_backend_shard_gate_reads_only_current_run_logs_and_stays_read_only() -> None:
    backend_job = _backend_job()
    gate_source = CI_SHARD_GATE.read_text(encoding="utf-8")

    assert "actions: read" in backend_job
    assert "contents: read" in backend_job
    assert "GH_TOKEN: ${{ github.token }}" in backend_job
    assert "run: python3 -B tools/msa_ci_shard_gate.py" in backend_job
    assert "EXPECTED_PR_HEAD_SHA: ${{ github.event.pull_request.head.sha }}" in backend_job
    assert "attempts/{run_attempt}/jobs?per_page=100" in gate_source
    assert 'actions/jobs/{job_id}/logs' in gate_source
    assert "--allow-escape-sequences" in gate_source
    assert "analyze_job_log(log_text, metadata)" in gate_source
    assert "permissions:\n      actions: write" not in backend_job
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    assert "  push:\n    branches: [main]\n  pull_request:" in workflow


@pytest.mark.parametrize("failed_shard", range(1, SHARD_COUNT + 1))
def test_backend_aggregation_fails_for_each_failed_shard(
    failed_shard: int,
) -> None:
    env = {
        "INTEGRITY_RESULT": "success",
        "LINT_RESULT": "success",
        "CERTIFICATE_RESULT": "success",
        **{f"SHARD_{shard}_RESULT": "success" for shard in range(1, SHARD_COUNT + 1)},
    }
    env[f"SHARD_{failed_shard}_RESULT"] = "failure"
    cancelled_shard = 1 if failed_shard != 1 else 2
    env[f"SHARD_{cancelled_shard}_RESULT"] = "cancelled"

    result = subprocess.run(
        ["bash", "-c", _backend_aggregation_script()],
        check=False,
        capture_output=True,
        env=env,
        text=True,
    )

    assert result.returncode == 1
    assert (
        f"::error::BACKEND_DEPENDENCY=backend-shard-{failed_shard} RESULT=failure"
        in result.stdout
    )


@pytest.mark.parametrize("shard_result", ("cancelled", "skipped"))
def test_backend_aggregation_fails_when_sixth_shard_does_not_run(
    shard_result: str,
) -> None:
    env = {
        "INTEGRITY_RESULT": "success",
        "LINT_RESULT": "success",
        "CERTIFICATE_RESULT": "success",
        **{f"SHARD_{shard}_RESULT": "success" for shard in range(1, SHARD_COUNT + 1)},
    }
    env["SHARD_6_RESULT"] = shard_result

    result = subprocess.run(
        ["bash", "-c", _backend_aggregation_script()],
        check=False,
        capture_output=True,
        env=env,
        text=True,
    )

    assert result.returncode == 1
    assert (
        "::error::BACKEND_DEPENDENCY=backend-shard-6 "
        f"RESULT={shard_result}"
    ) in result.stdout


def test_workflow_shard_definitions_match_the_single_count_source() -> None:
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    expected_jobs = {f"backend-{shard}" for shard in SHARD_IDS}
    declared_jobs = set(re.findall(r"^  (backend-shard-\d+):$", workflow, re.MULTILINE))
    run_shards = set(re.findall(r"--run-shard (shard-\d+)", workflow))
    expected_indices = {str(index) for index in range(1, SHARD_COUNT + 1)}
    backend_job = _backend_job()
    dependency_jobs = set(
        re.findall(r"^      - (backend-shard-\d+)$", backend_job, re.MULTILINE)
    )
    result_mappings = set(
        re.findall(
            r"^\s+SHARD_(\d+)_RESULT: \$\{\{ needs\.backend-shard-(\d+)\.result \}\}$",
            backend_job,
            re.MULTILINE,
        )
    )
    checked_mappings = set(
        re.findall(
            r'^\s+check_result backend-shard-(\d+) "\$SHARD_(\d+)_RESULT"$',
            backend_job,
            re.MULTILINE,
        )
    )
    expected_mappings = {(index, index) for index in expected_indices}

    assert declared_jobs == expected_jobs
    assert run_shards == set(SHARD_IDS)
    assert dependency_jobs == expected_jobs
    assert result_mappings == expected_mappings
    assert checked_mappings == expected_mappings


def test_required_ci_check_job_ids_remain_unchanged() -> None:
    ci_workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    title_workflow = ACCEPTANCE_TITLE_WORKFLOW.read_text(encoding="utf-8")

    assert "\n  backend:\n" in ci_workflow
    assert "\n  frontend:\n" in ci_workflow
    assert "\n  acceptance-title:\n" in title_workflow
