from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
ACCEPTANCE_TITLE_WORKFLOW = (
    REPO_ROOT / ".github" / "workflows" / "acceptance-title.yml"
)
BACKEND_CONDITION = (
    "if: ${{ always() && (contains(needs.*.result, 'failure') "
    "|| !contains(needs.*.result, 'cancelled')) }}"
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


def test_backend_condition_only_suppresses_cancellation_without_failure() -> None:
    backend_job = _backend_job()
    assert BACKEND_CONDITION in backend_job

    result_sets = [
        (["success", "cancelled"], False),
        (["failure", "cancelled"], True),
        (["failure", "success"], True),
        (["success", "skipped"], True),
    ]
    for results, should_run in result_sets:
        # Mirrors the workflow expression's failure-first cancellation rule.
        assert ("failure" in results or "cancelled" not in results) is should_run


@pytest.mark.parametrize("failed_shard", range(1, 6))
def test_backend_aggregation_fails_for_each_failed_shard(
    failed_shard: int,
) -> None:
    env = {
        "INTEGRITY_RESULT": "success",
        "LINT_RESULT": "success",
        "CERTIFICATE_RESULT": "success",
        **{f"SHARD_{shard}_RESULT": "success" for shard in range(1, 6)},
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


def test_required_ci_check_job_ids_remain_unchanged() -> None:
    ci_workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    title_workflow = ACCEPTANCE_TITLE_WORKFLOW.read_text(encoding="utf-8")

    assert "\n  backend:\n" in ci_workflow
    assert "\n  frontend:\n" in ci_workflow
    assert "\n  acceptance-title:\n" in title_workflow
