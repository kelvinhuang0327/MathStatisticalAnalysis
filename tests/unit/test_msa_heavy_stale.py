# pyright: reportPrivateUsage=false
from __future__ import annotations

import json
from pathlib import Path

import pytest
from tools.msa_heavy_stale import Exclusion, Job, _assess_job, _read_jobs


def _record(
    task_id: str,
    name: str,
    *,
    state: str = "queued",
    command: list[str] | None = None,
    submitted_at: str = "2026-12-27T10:00:00+00:00",
    started_at: str | None = None,
    exit_code: int | None = None,
    cwd: str | None = None,
) -> Job:
    return Job(
        task_id,
        name,
        state,
        {
            "task_id": task_id,
            "name": name,
            "state": state,
            "command": command if command is not None else ["python", "-c", "pass"],
            "submitted_at": submitted_at,
            "started_at": started_at,
            "exit_code": exit_code,
            "cwd": cwd,
        },
        Path("/synthetic") / task_id / name / "job.json",
    )


def _owner(scratch_root: Path, task_id: str, branch: str = "topic/branch") -> None:
    entry = scratch_root / "run-guard-20261227" / task_id
    entry.mkdir(parents=True, exist_ok=True)
    (entry / "owner.json").write_text(
        json.dumps({"code": task_id, "branch": branch}), encoding="utf-8"
    )


def _evaluate(
    job: Job,
    jobs: tuple[Job, ...],
    scratch_root: Path,
    *,
    exclusions: tuple[Exclusion, ...] | None = (),
    merged_prs: tuple[dict[str, object], ...] | None = (),
):
    return _assess_job(
        job,
        jobs,
        scratch_root=scratch_root,
        exclusions=exclusions,
        merged_prs=merged_prs,
    )


def test_done_record_is_positive_and_missing_done_is_not_positive(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    _owner(scratch, "task-done")
    done_job = _record("task-done", "queued-job")
    (scratch / "run-guard-20261227" / "task-done" / "DONE").write_text("{}", encoding="utf-8")
    positive = _evaluate(done_job, (done_job,), scratch)
    assert (positive.not_needed, positive.basis) == (True, "任務 task-done 已有 DONE 紀錄")

    _owner(scratch, "task-open")
    open_job = _record("task-open", "queued-job")
    negative = _evaluate(open_job, (open_job,), scratch)
    assert negative.not_needed is False


def test_merged_pr_requires_the_job_cwd_to_be_on_that_pr_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools import msa_heavy_stale

    scratch = tmp_path / "scratch"
    _owner(scratch, "task-merged")
    job = _record("task-merged", "queued-job", cwd="/synthetic/worktree")
    merged: tuple[dict[str, object], ...] = (
        {
            "number": 1199,
            "headRefName": "topic/branch",
            "headRefOid": "same-commit",
            "mergedAt": "2026-12-27T12:00:00Z",
        },
    )
    def matching_identity(_cwd: object) -> tuple[str, str]:
        return "topic/branch", "same-commit"

    monkeypatch.setattr(msa_heavy_stale, "_git_identity", matching_identity)
    positive = _evaluate(job, (job,), scratch, merged_prs=merged)
    assert positive.not_needed is True
    assert "PR #1199 已合併" in positive.basis

    def different_identity(_cwd: object) -> tuple[str, str]:
        return "topic/branch", "different-commit"

    monkeypatch.setattr(msa_heavy_stale, "_git_identity", different_identity)
    near_miss = _evaluate(job, (job,), scratch, merged_prs=merged)
    assert near_miss.not_needed is False
    assert "分支不同" in near_miss.basis or "沒有符合" in near_miss.basis


def test_only_one_excluded_strategy_is_positive(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    _owner(scratch, "task-excluded")
    excluded = Exclusion("BIG_LOTTO", "legacy_biglotto__evolution_engine__3df019c31ce4", "v0.5")
    job = _record(
        "task-excluded",
        "profile",
        command=["python", "tools/profile_biglotto_evolution_f4perf.py", "--output", "result.json"],
    )
    positive = _evaluate(job, (job,), scratch, exclusions=(excluded,))
    assert positive.not_needed is True
    assert "唯一目標" in positive.basis

    multi_target = _record(
        "task-excluded",
        "profile-all",
        command=[
            "python",
            "--strategy-id",
            excluded.strategy_id,
            "--all-strategies",
        ],
    )
    near_miss = _evaluate(multi_target, (multi_target,), scratch, exclusions=(excluded,))
    assert near_miss.not_needed is False


def test_newer_same_command_success_is_positive_but_different_command_is_not(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / "scratch"
    _owner(scratch, "task-rerun")
    command = ["python", "tools/replay.py", "--lottery", "BIG_LOTTO"]
    older = _record("task-rerun", "older", command=command)
    newer = _record(
        "task-rerun",
        "newer",
        state="succeeded",
        command=command,
        submitted_at="2026-12-27T11:00:00+00:00",
        exit_code=0,
    )
    positive = _evaluate(older, (older, newer), scratch)
    assert positive.not_needed is True
    assert "較新同命令成功" in positive.basis

    different = _record(
        "task-rerun",
        "different",
        state="succeeded",
        command=["python", "tools/other.py"],
        submitted_at="2026-12-27T11:00:00+00:00",
        exit_code=0,
    )
    near_miss = _evaluate(older, (older, different), scratch)
    assert near_miss.not_needed is False


def test_missing_evidence_fields_are_unknown(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    _owner(scratch, "task-unknown")
    job = Job("task-unknown", "missing", "queued", {"state": "queued"}, Path("/synthetic/job.json"))
    result = _evaluate(job, (job,), scratch, merged_prs=None, exclusions=None)
    assert result.not_needed is None
    assert "缺失" in result.basis or "無法判讀" in result.basis


def test_read_jobs_keeps_terminal_records_for_same_task_evidence(tmp_path: Path) -> None:
    root = tmp_path / "heavy-jobs"
    queued = root / "task" / "queued"
    queued.mkdir(parents=True)
    (queued / "job.json").write_text(json.dumps({"state": "queued"}), encoding="utf-8")
    terminal = root / "task" / "done"
    terminal.mkdir()
    (terminal / "job.json").write_text(json.dumps({"state": "succeeded"}), encoding="utf-8")
    broken = root / "task" / "broken"
    broken.mkdir()
    (broken / "job.json").write_text("{broken", encoding="utf-8")

    jobs = _read_jobs(root)
    assert [(job.name, job.state) for job in jobs] == [
        ("broken", "UNKNOWN"),
        ("done", "succeeded"),
        ("queued", "queued"),
    ]
