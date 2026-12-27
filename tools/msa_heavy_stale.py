#!/usr/bin/env python3
"""Read-only report of queued or running heavy jobs with verified stale evidence."""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_STATE_ROOT = ROOT / ".task-data" / "_scratch" / "heavy-jobs"
DEFAULT_SCRATCH_ROOT = ROOT / ".task-data" / "_scratch"
EXCLUSIONS_PATH = ROOT / "config" / "ranking_coverage_exclusions.json"
DEFAULT_CAPACITY = 3
ACTIVE_STATES = frozenset({"queued", "running"})
TERMINAL_STATES = frozenset({"succeeded", "failed", "stopped", "disappeared"})
SAFE_TASK_COMPONENT = re.compile(r"[A-Za-z0-9_-]+\Z")
SAFE_JOB_COMPONENT = re.compile(r"[A-Za-z0-9._-]+\Z")
COMMIT_SUFFIX = re.compile(r"(?:^|[-_])([0-9a-fA-F]{5,40})\Z")

# This profile is a single-adapter benchmark. Its job.json does not carry a
# strategy ID argument, so its source's stated adapter/version is mapped here.
SINGLE_ADAPTER_PROFILES: dict[str, tuple[str, str]] = {
    "profile_biglotto_evolution_f4perf.py": (
        "legacy_biglotto__evolution_engine__3df019c31ce4",
        "v0.5",
    )
}


@dataclass(frozen=True, slots=True)
class Exclusion:
    lottery_type: str
    strategy_id: str
    strategy_version: str


@dataclass(frozen=True, slots=True)
class Job:
    task_id: str
    name: str
    state: str
    record: dict[str, object] | None
    path: Path
    unreadable_reason: str | None = None


@dataclass(frozen=True, slots=True)
class Assessment:
    not_needed: bool | None
    basis: str


def _json_object(path: Path) -> dict[str, object] | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        value: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return cast(dict[str, object], value) if isinstance(value, dict) else None


def _load_exclusions(path: Path = EXCLUSIONS_PATH) -> tuple[Exclusion, ...] | None:
    value = _json_object(path)
    if value is None or not isinstance(value.get("exclusions"), list):
        return None
    result: list[Exclusion] = []
    for row in cast(list[object], value["exclusions"]):
        if not isinstance(row, dict):
            return None
        typed_row = cast(dict[str, object], row)
        lottery = typed_row.get("lottery_type")
        strategy_id = typed_row.get("strategy_id")
        strategy_version = typed_row.get("strategy_version")
        if not all(
            isinstance(item, str) and item
            for item in (lottery, strategy_id, strategy_version)
        ):
            return None
        result.append(Exclusion(str(lottery), str(strategy_id), str(strategy_version)))
    return tuple(result)


def _read_job_record(item: tuple[str, str, Path]) -> dict[str, object] | None:
    return _json_object(item[2])


def _read_jobs(state_root: Path) -> tuple[Job, ...]:
    paths: list[tuple[str, str, Path]] = []
    if state_root.is_symlink() or not state_root.is_dir():
        return ()
    try:
        task_dirs = sorted(state_root.iterdir(), key=lambda path: path.name)
    except OSError:
        return ()
    for task_dir in task_dirs:
        if task_dir.is_symlink() or not task_dir.is_dir():
            continue
        try:
            job_dirs = sorted(task_dir.iterdir(), key=lambda path: path.name)
        except OSError:
            continue
        for job_dir in job_dirs:
            if job_dir.is_symlink() or not job_dir.is_dir():
                continue
            record_path = job_dir / "job.json"
            if not record_path.exists() and not record_path.is_symlink():
                continue
            paths.append((task_dir.name, job_dir.name, record_path))
    with ThreadPoolExecutor(max_workers=8) as pool:
        records = tuple(pool.map(_read_job_record, paths))
    jobs: list[Job] = []
    for (task_id, name, record_path), record in zip(paths, records, strict=True):
        if record is None:
            jobs.append(Job(task_id, name, "UNKNOWN", None, record_path, "job.json 無法安全讀取"))
            continue
        state = record.get("state")
        if isinstance(state, str) and (state in ACTIVE_STATES or state in TERMINAL_STATES):
            jobs.append(Job(task_id, name, state, record, record_path))
        else:
            jobs.append(
                Job(task_id, name, "UNKNOWN", record, record_path,
                    "job.json 缺少可辨識的 state")
            )
    return tuple(jobs)


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _waiting_seconds(job: Job) -> float | None:
    if job.record is None:
        return None
    submitted = _parse_time(job.record.get("submitted_at"))
    if submitted is None:
        return None
    if job.state == "running":
        started = _parse_time(job.record.get("started_at"))
        if started is None or started < submitted:
            return None
        return (started - submitted).total_seconds()
    now = datetime.now(UTC)
    if submitted > now:
        return None
    return (now - submitted).total_seconds()


def _format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "UNKNOWN"
    whole = max(0, int(seconds))
    hours, remainder = divmod(whole, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _guard_entries(task_id: str, scratch_root: Path) -> tuple[Path, ...] | None:
    if SAFE_TASK_COMPONENT.fullmatch(task_id) is None:
        return None
    if scratch_root.is_symlink() or not scratch_root.is_dir():
        return None
    try:
        roots = sorted(
            (
                path
                for path in scratch_root.glob("run-guard-*")
                if path.is_dir() and not path.is_symlink()
            ),
            key=lambda path: path.name,
        )
    except OSError:
        return None
    if not roots:
        return None
    return tuple(root / task_id for root in roots)


def _task_done(task_id: str, scratch_root: Path) -> tuple[bool | None, dict[str, object] | None]:
    entries = _guard_entries(task_id, scratch_root)
    if entries is None:
        return None, None
    owner: dict[str, object] | None = None
    found_entry = False
    for entry in entries:
        if entry.is_symlink():
            continue
        marker = entry / "DONE"
        if marker.is_symlink():
            continue
        if marker.is_file():
            return True, owner or _json_object(entry / "owner.json")
        if entry.is_dir():
            found_entry = True
            loaded = _json_object(entry / "owner.json")
            if loaded is not None:
                owner = loaded
    if found_entry and owner is not None:
        return False, owner
    return None, owner


def _command_tokens(record: dict[str, object] | None) -> tuple[str, ...] | None:
    if record is None:
        return None
    command_value = record.get("command")
    if (
        not isinstance(command_value, list)
        or not command_value
        or not all(isinstance(arg, str) for arg in cast(list[object], command_value))
    ):
        return None
    tokens: list[str] = []
    for argument in cast(list[str], command_value):
        tokens.extend(part for part in re.split(r"[=,:;]", argument) if part)
    return tuple(tokens)


def _excluded_strategy_basis(
    record: dict[str, object] | None, exclusions: tuple[Exclusion, ...] | None
) -> tuple[bool | None, str]:
    if record is None or exclusions is None:
        return None, "策略目標或排除清單無法判讀"
    tokens = _command_tokens(record)
    if tokens is None:
        return None, "策略目標或排除清單無法判讀"
    if any(token in {"--all", "--all-strategies"} for token in tokens):
        return False, "工作包含多個或未知策略目標"

    known_ids = {item.strategy_id for item in exclusions}
    targeted_ids = sorted(known_ids.intersection(tokens))
    profile_target: tuple[str, str] | None = None
    command_value = record.get("command")
    if not isinstance(command_value, list) or not all(
        isinstance(argument, str) for argument in cast(list[object], command_value)
    ):
        return None, "策略命令無法判讀"
    command = cast(list[str], command_value)
    for argument in command:
        if Path(argument).name in SINGLE_ADAPTER_PROFILES:
            candidate = SINGLE_ADAPTER_PROFILES[Path(argument).name]
            if profile_target is not None and profile_target != candidate:
                return False, "工作包含多個單一策略 profile"
            profile_target = candidate

    if len(targeted_ids) > 1:
        return False, "工作包含多個排除策略目標"
    if targeted_ids:
        matching = [item for item in exclusions if item.strategy_id == targeted_ids[0]]
        versions = {item.strategy_version for item in matching if item.strategy_version in tokens}
        if len(matching) == 1:
            selected = matching[0]
        elif len(versions) == 1:
            selected = next(item for item in matching if item.strategy_version in versions)
        else:
            return None, "策略版本不明: 不能證明唯一排除目標"
    elif profile_target is not None:
        selected_tuple = profile_target
        matches = [
            item for item in exclusions
            if (item.strategy_id, item.strategy_version) == selected_tuple
        ]
        if len(matches) != 1:
            return False, "單一策略 profile 不在排除清單"
        selected = matches[0]
    else:
        return False, "沒有唯一的排除策略目標"
    return (
        True,
        f"唯一目標 {selected.strategy_id}@{selected.strategy_version} 在排除清單",
    )


def _merged_prs(repo_root: Path, timeout: float = 0.25) -> tuple[dict[str, object], ...] | None:
    command = [
        "gh", "pr", "list", "--state", "merged", "--limit", "1000",
            "--json", "number,headRefName,headRefOid,mergedAt",
    ]
    try:
        result = subprocess.run(
            command,
            cwd=repo_root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        value: object = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(value, list):
        return None
    rows: list[dict[str, object]] = []
    for item in cast(list[object], value):
        if not isinstance(item, dict):
            return None
        rows.append(cast(dict[str, object], item))
    return tuple(rows)


def _git_identity(cwd: object) -> tuple[str, str] | None:
    if not isinstance(cwd, str) or not cwd:
        return None
    path = Path(cwd)
    if not path.is_dir() or path.is_symlink():
        return None
    try:
        branch_result = subprocess.run(
            ["git", "-C", str(path), "symbolic-ref", "--quiet", "--short", "HEAD"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=1.5,
        )
        head_result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--verify", "HEAD"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=1.5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    branch = branch_result.stdout.strip()
    head = head_result.stdout.strip()
    if branch_result.returncode != 0 or head_result.returncode != 0 or not branch or not head:
        return None
    return branch, head


def _merged_pr_basis(
    job: Job,
    *,
    owner: dict[str, object] | None,
    merged_prs: tuple[dict[str, object], ...] | None,
) -> tuple[bool | None, str]:
    if merged_prs is None or owner is None:
        return None, "PR 合併資料或任務分支資料無法判讀"
    owner_branch = owner.get("branch")
    if not isinstance(owner_branch, str) or not owner_branch:
        return None, "任務登記沒有分支"
    matching_prs = [
        pr
        for pr in merged_prs
        if pr.get("headRefName") == owner_branch
        and isinstance(pr.get("headRefOid"), str)
        and isinstance(pr.get("mergedAt"), str)
    ]
    if not matching_prs:
        return False, "任務分支沒有已合併 PR"
    identity = _git_identity(job.record.get("cwd") if job.record is not None else None)
    if identity is None:
        return None, "無法驗證工作目錄的 Git 分支與提交"
    job_branch, job_head = identity
    if job_branch != owner_branch:
        return False, "工作目錄分支與已合併 PR 分支不同"
    if len(matching_prs) > 1:
        numbers = ",".join(str(pr.get("number", "?")) for pr in matching_prs)
        return None, f"同分支有多筆已合併 PR: 無法唯一對應 ({numbers})"
    number = matching_prs[0].get("number")
    if job_head != matching_prs[0].get("headRefOid"):
        return False, "工作目錄提交與已合併 PR 的提交不同"
    return True, f"PR #{number} 已合併: 工作目錄分支吻合 {owner_branch}"


def _newer_success_basis(job: Job, all_jobs: tuple[Job, ...]) -> tuple[bool | None, str]:
    if job.record is None:
        return None, "工作命令或提交時間缺失"
    command_value = job.record.get("command")
    submitted = _parse_time(job.record.get("submitted_at"))
    if (
        not isinstance(command_value, list)
        or not command_value
        or not all(isinstance(arg, str) for arg in cast(list[object], command_value))
    ):
        return None, "工作命令缺失"
    if submitted is None:
        return None, "提交時間缺失"
    maybe_incomplete = False
    for newer in all_jobs:
        if newer.task_id != job.task_id or newer.record is None:
            continue
        newer_command = newer.record.get("command")
        if newer_command != command_value or newer.record.get("state") != "succeeded":
            continue
        newer_at = _parse_time(newer.record.get("submitted_at"))
        if newer_at is None:
            maybe_incomplete = True
            continue
        if newer_at > submitted and newer.record.get("exit_code") == 0:
            return True, f"同任務較新同命令成功: {newer.name}"
    if maybe_incomplete:
        return None, "同命令成功工作的提交時間缺失"
    return False, "沒有較新的同任務同命令成功紀錄"


def _assess_job(
    job: Job,
    all_jobs: tuple[Job, ...],
    *,
    scratch_root: Path,
    exclusions: tuple[Exclusion, ...] | None,
    merged_prs: tuple[dict[str, object], ...] | None,
) -> Assessment:
    if job.state == "UNKNOWN" or job.record is None:
        return Assessment(None, job.unreadable_reason or "工作紀錄不完整")
    done, owner = _task_done(job.task_id, scratch_root)
    if done is True:
        return Assessment(True, f"任務 {job.task_id} 已有 DONE 紀錄")

    checks: list[tuple[bool | None, str]] = []
    checks.append(_merged_pr_basis(job, owner=owner, merged_prs=merged_prs))
    checks.append(_excluded_strategy_basis(job.record, exclusions))
    checks.append(_newer_success_basis(job, all_jobs))
    for proven, basis in checks:
        if proven is True:
            return Assessment(True, basis)
    if done is None or any(proven is None for proven, _ in checks):
        unknown_basis = next(
            (basis for proven, basis in checks if proven is None),
            "任務 DONE 狀態無法判讀",
        )
        return Assessment(None, unknown_basis)
    return Assessment(False, "沒有符合四種可驗證的不必跑依據")


def _old_version_notes(names: tuple[str, ...], repo_root: Path) -> dict[str, str]:
    prefixes = {
        match.group(1).lower()
        for name in names
        if (match := COMMIT_SUFFIX.search(name)) is not None
    }
    if not prefixes:
        return {}
    try:
        result = subprocess.run(
            ["git", "rev-list", "refs/remotes/origin/main"],
            cwd=repo_root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=1,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode != 0:
        return {}
    history = tuple(line.strip().lower() for line in result.stdout.splitlines() if line.strip())
    if not history:
        return {}
    current = history[0]
    notes: dict[str, str] = {}
    for prefix in prefixes:
        matches = [commit for commit in history if commit.startswith(prefix)]
        if len(matches) == 1 and matches[0] != current:
            notes[prefix] = f"版本較舊 ({prefix})"
    return notes


def _stop_command(job: Job) -> str | None:
    if (
        SAFE_TASK_COMPONENT.fullmatch(job.task_id) is None
        or SAFE_JOB_COMPONENT.fullmatch(job.name) is None
    ):
        return None
    return (
        "tools/msa_heavy_submit.py stop "
        f"--task-id {shlex.quote(job.task_id)} --name {shlex.quote(job.name)}"
    )


def render_report(
    jobs: tuple[Job, ...],
    *,
    scratch_root: Path,
    exclusions: tuple[Exclusion, ...] | None,
    merged_prs: tuple[dict[str, object], ...] | None,
    repo_root: Path,
    capacity: int = DEFAULT_CAPACITY,
) -> tuple[str, int]:
    active_jobs = tuple(job for job in jobs if job.state in ACTIVE_STATES or job.state == "UNKNOWN")
    active_count = sum(job.state == "running" for job in active_jobs)
    waiting_count = sum(job.state == "queued" for job in active_jobs)
    proven_running = 0
    lines = [
        f"名額 {capacity}; 執行中 {active_count}; 等待 {waiting_count}; "
        "可讓出的名額 0"
    ]
    assessed: list[tuple[Job, Assessment]] = []
    for job in active_jobs:
        if job.state == "UNKNOWN":
            assessed.append((job, Assessment(None, job.unreadable_reason or "工作紀錄不完整")))
        else:
            assessed.append(
                (
                    job,
                    _assess_job(
                        job,
                        jobs,
                        scratch_root=scratch_root,
                        exclusions=exclusions,
                        merged_prs=merged_prs,
                    ),
                )
            )
    proven_running = sum(
        job.state == "running" and assessment.not_needed is True
        for job, assessment in assessed
    )
    lines[0] = (
        f"名額 {capacity}; 執行中 {active_count}; 等待 {waiting_count}; "
        f"可讓出的名額 {proven_running}"
    )
    old_versions = _old_version_notes(
        tuple(job.name for job in active_jobs),
        repo_root,
    )
    for job, assessment in assessed:
        age = _format_duration(_waiting_seconds(job))
        not_needed = {True: "是", False: "否", None: "UNKNOWN"}[assessment.not_needed]
        match = COMMIT_SUFFIX.search(job.name)
        version = old_versions.get(match.group(1).lower()) if match is not None else None
        version_text = f"; {version}" if version else ""
        lines.append(
            f"{job.state.upper()} {job.task_id}/{job.name}; 已等 {age}; "
            f"不必跑 {not_needed}; 依據 {assessment.basis}{version_text}"
        )
        if assessment.not_needed is True:
            command = _stop_command(job)
            if command is not None:
                lines.append(f"  建議停止指令 (由該任務或 Owner 決定): {command}")
    return "\n".join(lines) + "\n", proven_running


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", type=Path, default=DEFAULT_STATE_ROOT)
    parser.add_argument("--scratch-root", type=Path, default=DEFAULT_SCRATCH_ROOT)
    parser.add_argument("--capacity", type=int, default=DEFAULT_CAPACITY)
    parser.add_argument("--pr-timeout-seconds", type=float, default=0.25)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(sys.argv[1:] if argv is None else argv)
    if args.capacity < 1 or args.pr_timeout_seconds <= 0:
        print("capacity and PR timeout must be positive", file=sys.stderr)
        return 2
    jobs = _read_jobs(args.state_root)
    exclusions = _load_exclusions()
    merged_prs = _merged_prs(ROOT, args.pr_timeout_seconds)
    report, _ = render_report(
        jobs,
        scratch_root=args.scratch_root,
        exclusions=exclusions,
        merged_prs=merged_prs,
        repo_root=ROOT,
        capacity=args.capacity,
    )
    print(f"PR 合併資料: {'已讀取' if merged_prs is not None else 'UNKNOWN'}")
    print(report, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
