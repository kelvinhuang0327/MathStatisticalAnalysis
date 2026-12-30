#!/usr/bin/env python3
"""Render the single-file MSA handover and cleanup ledger."""
# ruff: noqa: RUF001 -- the user-facing page is written in Traditional Chinese.

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from datetime import time as datetime_time
from pathlib import Path
from typing import Any, TextIO, cast
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import msa_run_guard
from tools.msa_ledger_digest import build_digest, parse_replacement_references, pr_lookup
from tools.msa_ledger_resources import build_resources
from tools.msa_reclaim_plan import LIST_CATEGORIES, WORKTREE_CATEGORIES

TAIPEI = ZoneInfo("Asia/Taipei")
RUN_GUARD = re.compile(r"^run-guard-(\d{8}|\d{4}-\d{2}-\d{2})$")
INDEX_PREFIXES = ("branch-", "goal-", "output-root-", "continued-", "pr-")
GIB = 1024**3
LARGE_FILE_BYTES = 100 * 1024**2
FULL_SCAN_AGE = timedelta(hours=20)
STALE_SCAN_AGE = timedelta(hours=36)
ALERT_RESET_BYTES = 12 * GIB
PAGE_LIMIT = 150
INTERRUPTED_WINDOW = timedelta(days=3)
ACTIVE_WINDOW = timedelta(minutes=60)
CLEAR_CATEGORIES = frozenset(
    {"DELETE_NOW", "BACKUP_DELETE_NOW", "CLONE_DELETE_NOW", "SCRATCH_DELETE_NOW"}
)
SAVE_CATEGORIES = frozenset({"SALVAGE_NOW", "UNPUSHED", "DIRTY_NOT_SALVAGEABLE"})
PR_FIELDS = (
    "number,title,url,state,isDraft,mergeable,reviewDecision,statusCheckRollup,"
    "headRefName,headRefOid,baseRefName,updatedAt,mergedAt,closedAt"
)
PR_DETAIL_FIELDS = (
    "number,title,body,url,state,isDraft,mergeable,reviewDecision,statusCheckRollup,"
    "headRefName,headRefOid,baseRefName,updatedAt,mergedAt,closedAt"
)
PR_SUMMARY_FIELDS = (
    "number,title,url,state,isDraft,mergeable,reviewDecision,"
    "headRefName,headRefOid,baseRefName,updatedAt,mergedAt,closedAt"
)
MAX_DIRECT_PR_DETAIL_READS = 20
MAX_LINKED_PR_DETAIL_READS = 24
MAX_PROGRESS_PR_REFERENCE_READS = 100
PR_DETAIL_CACHE_MAX_AGE = timedelta(hours=1)
JsonObject = dict[str, object]


def _as_object(value: object) -> JsonObject | None:
    if isinstance(value, dict):
        return cast(JsonObject, value)
    return None


def _object_list(value: object) -> list[JsonObject]:
    if not isinstance(value, list):
        return []
    items = cast(list[object], value)
    return [obj for item in items if (obj := _as_object(item)) is not None]


def _json_roundtrip(value: object) -> object:
    return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TAIPEI)
    return parsed.astimezone(UTC)


def _stamp(value: datetime) -> str:
    return value.astimezone(TAIPEI).isoformat(timespec="seconds")


def _display_stamp(value: object) -> str:
    parsed = _parse_time(value)
    return "查不到" if parsed is None else parsed.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M")


def _clean_text(value: object, *, limit: int = 160) -> str:
    if not isinstance(value, str) or not value.strip():
        return "查不到"
    text = " ".join(value.strip().split())
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _md(value: object, *, limit: int = 160) -> str:
    text = _clean_text(value, limit=limit)
    return text.replace("|", "\\|").replace("[", "\\[").replace("]", "\\]").replace("`", "\\`")


def _human_bytes(value: object) -> str:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        return "查不到"
    if value >= GIB:
        return f"{value / GIB:.1f} GiB"
    return f"{value / 1024**2:.1f} MiB"


def _read_object(path: Path) -> tuple[JsonObject | None, str | None]:
    try:
        if path.is_symlink() or not path.is_file():
            return None, "missing or unsafe file"
        loaded: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return None, str(exc)
    if not isinstance(loaded, dict):
        return None, "JSON value is not an object"
    return cast(JsonObject, loaded), None


def scan_run_guard(
    scratch_root: Path,
) -> tuple[list[JsonObject], int, int, int, list[str]]:
    """Read task codes once, including claims stored below helper indexes."""
    tasks: dict[str, JsonObject] = {}
    issues: list[str] = []
    if scratch_root.is_symlink() or not scratch_root.is_dir():
        return [], 0, 0, 0, ["scratch root is missing or unsafe"]

    roots: list[tuple[Path, datetime]] = []
    try:
        candidates = list(scratch_root.iterdir())
    except OSError as exc:
        return [], 0, 0, 0, [f"scratch root cannot be listed: {exc}"]
    for candidate in candidates:
        match = RUN_GUARD.fullmatch(candidate.name)
        if match is None or candidate.is_symlink() or not candidate.is_dir():
            continue
        try:
            day_text = match.group(1)
            day_format = "%Y%m%d" if len(day_text) == 8 else "%Y-%m-%d"
            day = datetime.strptime(day_text, day_format).replace(tzinfo=TAIPEI)
        except ValueError:
            issues.append(f"invalid run-guard date: {candidate.name}")
            continue
        roots.append((candidate, day))

    authoritative: set[str] = set()
    for root, root_day in sorted(roots, key=lambda item: item[1]):
        try:
            children = list(root.iterdir())
        except OSError as exc:
            issues.append(f"cannot list {root.name}: {exc}")
            continue
        primary_paths: list[Path] = []
        alias_paths: list[Path] = []
        for child in children:
            if child.is_symlink() or not child.is_dir() or child.name == "claims":
                continue
            if child.name.startswith(INDEX_PREFIXES):
                if (child / "owner.json").exists():
                    alias_paths.append(child)
                claims_root = child / "claims"
                if claims_root.is_symlink():
                    issues.append(f"{child.name}: claims directory is a symlink")
                    continue
                if not claims_root.is_dir():
                    continue
                try:
                    claims = list(claims_root.iterdir())
                except OSError as exc:
                    issues.append(f"{child.name}: cannot list claims: {exc}")
                    continue
                alias_paths.extend(
                    claim for claim in claims if not claim.is_symlink() and claim.is_dir()
                )
                continue
            primary_paths.append(child)

        # Canonical records win over index copies; aliases still fill fields missing
        # from the canonical directory but must not create extra task codes.
        task_records = [(path, False) for path in sorted(primary_paths)] + [
            (path, True) for path in sorted(alias_paths)
        ]
        for child, is_alias in task_records:
            owner_path = child / "owner.json"
            try:
                owner_path.lstat()
            except FileNotFoundError:
                owner_absent = True
            except OSError:
                owner_absent = False
            else:
                owner_absent = False
            owner, owner_error = _read_object(owner_path)
            legacy_missing_owner = (
                owner_error == "missing or unsafe file"
                and owner_absent
                and root_day.date().isoformat() < "2026-12-13"
            )
            code_value = owner.get("code") if owner is not None else None
            code = code_value if isinstance(code_value, str) and code_value else child.name
            if owner_error is not None and not legacy_missing_owner:
                issues.append(f"{code}: owner.json {owner_error}")
            if not is_alias and owner is not None and code != child.name:
                issues.append(f"{child.name}: owner code does not match its directory")
                code = child.name

            done: JsonObject | None = None
            done_path = child / "DONE"
            if done_path.exists() or done_path.is_symlink():
                done, done_error = _read_object(done_path)
                if done_error is not None:
                    issues.append(f"{code}: DONE {done_error}")
                elif done is not None and done.get("code") not in (None, code):
                    issues.append(f"{code}: DONE code does not match its directory")
                    done = None

            task: JsonObject = {
                "code": code,
                "task_path": str(child),
                "owner": owner,
                "done": done,
                "released": (child / "RELEASED").is_file(),
                "root_day": _stamp(root_day),
                "legacy_before_done_format": root_day.date().isoformat() < "2026-12-21",
                "legacy_missing_owner": legacy_missing_owner,
            }
            if owner_error or (owner and owner.get("code") != code):
                task["record_issue"] = "unverified owner"
            previous = tasks.get(code)
            if previous is None:
                tasks[code] = task
                if not is_alias:
                    authoritative.add(code)
            else:
                if is_alias and code in authoritative:
                    # The index copy may be older than the canonical task record.
                    pass
                elif not is_alias and code not in authoritative:
                    previous["owner"] = owner
                    if done is not None:
                        previous["done"] = done
                    previous["root_day"] = task["root_day"]
                    authoritative.add(code)
                elif previous.get("owner") != owner and not is_alias:
                    previous["owner"] = None
                    previous["record_issue"] = "conflicting owner records"
                    issues.append(f"{code}: conflicting owner records")
                previous_done = previous.get("done")
                if (
                    done is not None
                    and isinstance(previous_done, dict)
                    and done != previous_done
                    and not is_alias
                ):
                    previous["done"] = None
                    previous["record_issue"] = "conflicting DONE records"
                    issues.append(f"{code}: conflicting DONE records")
                elif done is not None and previous_done is None:
                    previous["done"] = done
                previous["released"] = previous.get("released") is True or task["released"] is True
                previous["legacy_before_done_format"] = (
                    previous.get("legacy_before_done_format") is True
                    or task["legacy_before_done_format"] is True
                )
                previous["legacy_missing_owner"] = (
                    previous.get("legacy_missing_owner") is True
                    or task["legacy_missing_owner"] is True
                )

    records = list(tasks.values())
    chains = build_chains(records)
    legacy_count = sum(
        1
        for task in records
        if task.get("legacy_before_done_format") is True and task.get("done") is None
    )
    legacy_owner_count = sum(1 for task in records if task.get("legacy_missing_owner") is True)
    return chains, len(tasks), legacy_count, legacy_owner_count, issues


def _activity(task: JsonObject) -> datetime:
    owner = _as_object(task.get("owner"))
    done = _as_object(task.get("done"))
    candidates: list[datetime] = []
    if done is not None:
        value = _parse_time(done.get("finished_at"))
        if value is not None:
            candidates.append(value)
    if owner is not None:
        for key in ("last_activity_at", "created_at"):
            value = _parse_time(owner.get(key))
            if value is not None:
                candidates.append(value)
    root_day = _parse_time(task.get("root_day"))
    if root_day is not None:
        candidates.append(root_day)
    return max(candidates) if candidates else datetime.min.replace(tzinfo=UTC)


def system_boot_time() -> datetime | None:
    """Return the kernel boot time when the platform exposes it."""
    if sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["sysctl", "-n", "kern.boottime"],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        match = re.search(r"\bsec\s*=\s*(\d+)", result.stdout) if result.returncode == 0 else None
        return datetime.fromtimestamp(int(match.group(1)), UTC) if match is not None else None
    if sys.platform.startswith("linux"):
        try:
            for line in Path("/proc/stat").read_text(encoding="ascii").splitlines():
                if line.startswith("btime "):
                    return datetime.fromtimestamp(int(line.split()[1]), UTC)
        except (OSError, UnicodeError, ValueError, IndexError):
            return None
    return None


def _safe_task_directory(value: object, scratch_root: Path) -> Path | None:
    if not isinstance(value, str) or not value:
        return None
    raw = Path(value)
    if not raw.is_absolute() or raw.is_symlink():
        return None
    resolved = raw.resolve(strict=False)
    try:
        resolved.relative_to(scratch_root.resolve())
    except ValueError:
        return None
    return raw


def _task_progress_line(task: JsonObject, scratch_root: Path) -> str:
    owner = _as_object(task.get("owner")) or {}
    candidates = [
        _safe_task_directory(owner.get("output_root_path"), scratch_root),
        _safe_task_directory(task.get("task_path"), scratch_root),
    ]
    for directory in candidates:
        if directory is None:
            continue
        path = directory / "progress.md"
        try:
            if path.is_symlink() or not path.is_file():
                continue
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            return "查不到"
        for line in reversed(lines):
            if line.strip():
                return _clean_text(line, limit=180)
    return "查不到"


def _quick_task_write(task: JsonObject, scratch_root: Path) -> tuple[datetime | None, bool]:
    owner = _as_object(task.get("owner")) or {}
    directories = [
        _safe_task_directory(task.get("task_path"), scratch_root),
        _safe_task_directory(owner.get("output_root_path"), scratch_root),
    ]
    latest: float | None = None
    seen: set[Path] = set()
    for directory in directories:
        if directory is None or directory in seen:
            continue
        seen.add(directory)
        for name in ("owner.json", "DONE", "progress.md"):
            path = directory / name
            try:
                metadata = path.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                return None, True
            if not path.is_symlink() and path.is_file():
                latest = metadata.st_mtime if latest is None else max(latest, metadata.st_mtime)
    if latest is None:
        return None, False
    try:
        return datetime.fromtimestamp(latest, UTC), False
    except (OverflowError, OSError, ValueError):
        return None, True


def read_task_activity(
    task: JsonObject,
    *,
    scratch_root: Path,
    now: datetime,
    boot_time: datetime | None,
    activity_reader: Callable[[Path], tuple[float | None, bool]],
    worktree_reader: Callable[[str, float], float | None],
) -> tuple[datetime | None, bool]:
    quick_write, quick_unknown = _quick_task_write(task, scratch_root)
    if quick_unknown:
        return None, True
    if (
        quick_write is not None
        and now.astimezone(UTC) - quick_write <= ACTIVE_WINDOW
        and (boot_time is None or quick_write >= boot_time.astimezone(UTC))
    ):
        return quick_write, False
    owner = _as_object(task.get("owner")) or {}
    directories = [
        _safe_task_directory(task.get("task_path"), scratch_root),
        _safe_task_directory(owner.get("output_root_path"), scratch_root),
    ]
    latest: float | None = None
    uncertain = False
    seen: set[Path] = set()
    for directory in directories:
        if directory is None or directory in seen:
            continue
        seen.add(directory)
        try:
            modified, overflow = activity_reader(directory)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            uncertain = True
            continue
        uncertain = uncertain or overflow
        if modified is not None:
            latest = modified if latest is None else max(latest, modified)
    branch = owner.get("branch")
    if isinstance(branch, str) and branch:
        try:
            modified = worktree_reader(branch, now.timestamp())
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            uncertain = True
        else:
            if modified is not None:
                latest = modified if latest is None else max(latest, modified)
    if uncertain or latest is None:
        return None, uncertain
    try:
        return datetime.fromtimestamp(latest, UTC), False
    except (OverflowError, OSError, ValueError):
        return None, True


def _linked_pr(
    task: JsonObject,
    *,
    prs: list[JsonObject] | None,
    scratch_root: Path,
    fallback_pr: object = None,
    fallback_branch: object = None,
    fallback_ambiguous: bool = False,
) -> tuple[JsonObject | None, bool, bool]:
    if fallback_ambiguous:
        return None, True, True
    owner = _as_object(task.get("owner")) or {}
    number = owner.get("pr")
    branch = owner.get("branch")
    if _valid_pr_number(number):
        if prs is None:
            return None, True, True
        by_number, _by_branch = pr_lookup(prs)
        number_int = cast(int, number)
        return by_number.get(number_int), number_int not in by_number, True
    if _valid_pr_number(fallback_pr):
        if prs is None:
            return None, True, True
        by_number, _by_branch = pr_lookup(prs)
        fallback_number = cast(int, fallback_pr)
        return by_number.get(fallback_number), fallback_number not in by_number, True
    if not isinstance(branch, str) or not branch:
        branch = fallback_branch
    if isinstance(branch, str) and branch:
        if prs is None:
            return None, True, True
        _by_number, by_branch = pr_lookup(prs)
        matches = [pr for pr in prs if pr.get("headRefName") == branch]
        if len(matches) > 1:
            return None, True, True
        linked_by_branch = by_branch.get(branch)
        if linked_by_branch is not None:
            return linked_by_branch, False, True
        return None, False, True
    return None, False, False


def _progress_pr_reference(task: JsonObject, *, scratch_root: Path) -> tuple[int | None, bool]:
    owner = _as_object(task.get("owner")) or {}
    directories = [
        _safe_task_directory(owner.get("output_root_path"), scratch_root),
        _safe_task_directory(task.get("task_path"), scratch_root),
    ]
    seen: set[Path] = set()
    numbers: set[int] = set()
    for directory in directories:
        if directory is None or directory in seen:
            continue
        seen.add(directory)
        path = directory / "progress.md"
        if path.is_symlink():
            return None, True
        try:
            if not path.is_file():
                continue
            if path.stat().st_size > 4 * 1024 * 1024:
                return None, True
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None, True
        numbers.update(
            int(match.group(1)) for match in re.finditer(r"(?i)\bPR\s+#([1-9][0-9]*)\b", content)
        )
        if len(numbers) > 1:
            return None, True
    return (next(iter(numbers)), False) if numbers else (None, False)


def classify_task_status(
    task: JsonObject,
    *,
    now: datetime,
    boot_time: datetime | None,
    last_write: datetime | None,
    activity_unknown: bool,
    has_followup: bool,
    merged_pr: bool,
    pr_unknown: bool,
    open_pr: bool = False,
) -> str:
    if task.get("record_issue"):
        return "查不到"
    if _as_object(task.get("done")) is not None:
        return _status(task)
    if task.get("released") is True:
        return "已釋放"
    if task.get("legacy_before_done_format") is True:
        return "歷史未確認"
    if merged_pr:
        return "PR 已合併但沒結案"
    if has_followup:
        return "已由後續代號接手"
    if open_pr:
        return _status(task)
    if pr_unknown or activity_unknown or last_write is None:
        return "查不到"
    current = now.astimezone(UTC)
    if last_write > current + timedelta(minutes=1):
        return "查不到"
    if current - last_write > ACTIVE_WINDOW:
        return "已停"
    if boot_time is None:
        return "查不到"
    if last_write < boot_time.astimezone(UTC):
        return "已停"
    return "進行中"


def guard_output_activity(path: Path) -> tuple[float | None, bool]:
    return msa_run_guard._output_activity(path)  # pyright: ignore[reportPrivateUsage]


def guard_worktree_activity(branch: str, now_epoch: float) -> float | None:
    return msa_run_guard._worktree_activity(branch, now_epoch)  # pyright: ignore[reportPrivateUsage]


def guard_worktree_activity_at_path(
    branch: str, now_epoch: float, worktree_path: Path | None
) -> float | None:
    return msa_run_guard._worktree_activity(  # pyright: ignore[reportPrivateUsage]
        branch,
        now_epoch,
        worktree_path=worktree_path,
        path_resolved=True,
    )


def scan_worktree_paths(repo_root: Path) -> dict[str, Path] | None:
    """Read the worktree list once so activity checks do not repeat that scan."""
    try:
        result = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "worktree", "list", "--porcelain"],
            cwd=repo_root,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    paths: dict[str, Path] = {}
    duplicate: set[str] = set()
    worktree: Path | None = None
    for line in (*result.stdout.splitlines(), ""):
        if line.startswith("worktree "):
            worktree = Path(line.removeprefix("worktree "))
        elif line.startswith("branch ") and worktree is not None:
            branch = line.removeprefix("branch refs/heads/")
            if branch in paths:
                duplicate.add(branch)
            else:
                paths[branch] = worktree
        elif not line:
            worktree = None
    if duplicate:
        return None
    return paths


def apply_live_statuses(
    records: list[JsonObject],
    *,
    now: datetime,
    boot_time: datetime | None,
    scratch_root: Path,
    prs: list[JsonObject] | None,
    pr_stale: bool,
    progress_evidence: dict[str, int | None] | None = None,
    progress_diagnostics: list[JsonObject] | None = None,
    worktree_paths: dict[str, Path] | None = None,
    activity_reader: Callable[[Path], tuple[float | None, bool]] = guard_output_activity,
    worktree_reader: Callable[[str, float], float | None] = guard_worktree_activity,
) -> list[JsonObject]:
    """Attach observed filesystem state to visible and recent task chains."""
    if progress_evidence is None:
        progress_evidence = {}
        _linked_progress_pr_numbers(
            records,
            scratch_root=scratch_root,
            now=now,
            evidence=progress_evidence,
            diagnostics=progress_diagnostics,
        )
    _apply_progress_pr_evidence(
        records,
        progress_evidence,
        prs,
        diagnostics=progress_diagnostics if progress_diagnostics is not None else [],
    )
    cutoff = now.astimezone(UTC) - INTERRUPTED_WINDOW
    successors_by_code: dict[str, set[str]] = {}
    for chain in records:
        for member in _object_list(chain.get("members")):
            owner = _as_object(member.get("owner")) or {}
            prior = owner.get("continued_from")
            child = member.get("code")
            if isinstance(prior, str) and prior and isinstance(child, str) and child:
                successors_by_code.setdefault(prior, set()).add(child)
    successor_codes = set(successors_by_code)
    for chain in records:
        members = _object_list(chain.get("members"))
        member_by_code = {
            code: member for member in members if isinstance((code := member.get("code")), str)
        }
        handoffs: list[JsonObject] = []
        for code, successors in successors_by_code.items():
            member = member_by_code.get(code)
            if member is None or _as_object(member.get("done")) is not None:
                continue
            owner = _as_object(member.get("owner")) or {}
            created = _parse_time(owner.get("created_at")) or _parse_time(member.get("root_day"))
            if created is None or not cutoff <= created <= now.astimezone(UTC):
                continue
            handoffs.append({"from": code, "to": sorted(successors)})
        if handoffs:
            chain["handed_off"] = handoffs

    selected: list[JsonObject] = []
    seen: set[str] = set()
    for chain in records[:30]:
        selected.append(chain)
        seen.add(str(chain.get("code", "")))
    for chain in records:
        members = _object_list(chain.get("members"))
        current_task = next(
            (member for member in members if member.get("code") == chain.get("code")), None
        )
        if current_task is None:
            continue
        created = _parse_time((_as_object(current_task.get("owner")) or {}).get("created_at"))
        if created is None:
            created = _parse_time(current_task.get("root_day"))
        code = str(chain.get("code", ""))
        if created is not None and cutoff <= created <= now.astimezone(UTC) and code not in seen:
            selected.append(chain)
            seen.add(code)

    branches: set[str] = set()
    for chain in selected:
        members = _object_list(chain.get("members"))
        task = next((member for member in members if member.get("code") == chain.get("code")), None)
        if task is None or _as_object(task.get("done")) is not None:
            continue
        code = task.get("code")
        owner = _as_object(task.get("owner")) or {}
        branch = owner.get("branch")
        pr, pr_ambiguous, linked = _linked_pr(
            task,
            prs=prs,
            scratch_root=scratch_root,
            fallback_pr=chain.get("pr"),
            fallback_branch=chain.get("branch"),
            fallback_ambiguous=chain.get("pr_link_ambiguous") is True,
        )
        pr_unknown = pr_ambiguous or (pr_stale and linked)
        merged_pr = (
            not pr_unknown
            and pr is not None
            and (pr.get("state") == "MERGED" or bool(pr.get("mergedAt")))
        )
        open_pr = (
            not pr_unknown
            and pr is not None
            and pr.get("state") == "OPEN"
            and not bool(pr.get("mergedAt"))
        )
        quick_write, quick_unknown = _quick_task_write(task, scratch_root)
        quick_active = (
            not quick_unknown
            and quick_write is not None
            and now.astimezone(UTC) - quick_write <= ACTIVE_WINDOW
            and (boot_time is None or quick_write >= boot_time.astimezone(UTC))
        )
        if (
            isinstance(code, str)
            and code not in successors_by_code
            and isinstance(branch, str)
            and branch
            and task.get("released") is not True
            and task.get("legacy_before_done_format") is not True
            and not task.get("record_issue")
            and not pr_unknown
            and not merged_pr
            and not open_pr
            and not quick_active
        ):
            branches.add(branch)

    def worktree_activity_for(branch: str, now_epoch: float) -> float | None:
        if worktree_paths is None:
            return worktree_reader(branch, now_epoch)
        return guard_worktree_activity_at_path(branch, now_epoch, worktree_paths.get(branch))

    worktree_results: dict[str, float | None] = {}
    worktree_errors: dict[str, Exception] = {}
    if branches:
        with ThreadPoolExecutor(max_workers=min(4, len(branches))) as executor:
            futures = {
                branch: executor.submit(worktree_activity_for, branch, now.timestamp())
                for branch in sorted(branches)
            }
            for branch, future in futures.items():
                try:
                    worktree_results[branch] = future.result()
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                    worktree_errors[branch] = exc

    def cached_worktree_activity(branch: str, _now_epoch: float) -> float | None:
        if branch in worktree_errors:
            raise worktree_errors[branch]
        return worktree_results.get(branch)

    for chain in selected:
        code = str(chain.get("code", ""))
        members = _object_list(chain.get("members"))
        task = next((member for member in members if member.get("code") == code), None)
        if task is None:
            chain["live_status"] = "查不到"
            continue
        pr, pr_ambiguous, linked = _linked_pr(
            task,
            prs=prs,
            scratch_root=scratch_root,
            fallback_pr=chain.get("pr"),
            fallback_branch=chain.get("branch"),
            fallback_ambiguous=chain.get("pr_link_ambiguous") is True,
        )
        owner = _as_object(task.get("owner")) or {}
        pr_unknown = pr_ambiguous or (pr_stale and linked)
        merged_pr = (
            not pr_unknown
            and pr is not None
            and (pr.get("state") == "MERGED" or bool(pr.get("mergedAt")))
        )
        open_pr = (
            not pr_unknown
            and pr is not None
            and pr.get("state") == "OPEN"
            and not bool(pr.get("mergedAt"))
        )
        has_followup = code in successor_codes
        last_write: datetime | None = None
        activity_unknown = False
        if (
            _as_object(task.get("done")) is None
            and task.get("released") is not True
            and task.get("legacy_before_done_format") is not True
            and not task.get("record_issue")
            and not has_followup
            and not merged_pr
            and not open_pr
            and not pr_unknown
        ):
            last_write, activity_unknown = read_task_activity(
                task,
                scratch_root=scratch_root,
                now=now,
                boot_time=boot_time,
                activity_reader=activity_reader,
                worktree_reader=cached_worktree_activity,
            )
        live = classify_task_status(
            task,
            now=now,
            boot_time=boot_time,
            last_write=last_write,
            activity_unknown=activity_unknown,
            has_followup=has_followup,
            merged_pr=merged_pr,
            pr_unknown=pr_unknown,
            open_pr=open_pr,
        )
        chain["live_status"] = live
        if merged_pr and pr is not None:
            chain["merged_pr_number"] = pr.get("number")
        chain.pop("open_pr_number", None)
        if open_pr and pr is not None:
            open_pr_number = pr.get("number")
            if isinstance(open_pr_number, int) and not isinstance(open_pr_number, bool):
                chain["open_pr_number"] = open_pr_number
        chain["last_write"] = _stamp(last_write) if last_write is not None else None
        chain["interrupted_unclaimed"] = False
        created = _parse_time(owner.get("created_at")) or _parse_time(task.get("root_day"))
        stale_write = last_write is not None and (
            now.astimezone(UTC) - last_write > ACTIVE_WINDOW
            or (boot_time is not None and last_write < boot_time.astimezone(UTC))
        )
        can_verify_pr = not pr_unknown
        if (
            created is not None
            and cutoff <= created <= now.astimezone(UTC)
            and _as_object(task.get("done")) is None
            and task.get("released") is not True
            and task.get("legacy_before_done_format") is not True
            and not task.get("record_issue")
            and not has_followup
            and not merged_pr
            and not open_pr
            and can_verify_pr
            and not activity_unknown
            and stale_write
        ):
            chain["interrupted_unclaimed"] = True
            chain["progress_last_line"] = _task_progress_line(task, scratch_root)
            branch = owner.get("branch")
            handoff = f"新代號加 `--continue-of {code}`"
            if isinstance(branch, str) and branch:
                handoff += f"、`--branch {branch}`"
            goal = owner.get("goal")
            if isinstance(goal, str) and goal.strip():
                handoff += f"、`--goal {goal.strip()}`"
            chain["handoff_method"] = handoff
    return records


def _status(task: JsonObject) -> str:
    if task.get("record_issue"):
        return "查不到"
    done = _as_object(task.get("done"))
    if done is not None:
        outcome = done.get("outcome")
        return _clean_text(outcome, limit=32) if isinstance(outcome, str) else "已結案"
    if task.get("released") is True:
        return "已釋放"
    if task.get("legacy_before_done_format"):
        return "歷史未確認"
    return "進行中" if _as_object(task.get("owner")) is not None else "查不到"


def _next_step(task: JsonObject) -> str:
    done = _as_object(task.get("done"))
    if done is None:
        return "未結案"
    explicit = done.get("next_step")
    if isinstance(explicit, str) and explicit.strip():
        return _clean_text(explicit)
    reason = done.get("reason")
    if isinstance(reason, str) and reason.strip():
        normalized = reason.strip().casefold()
        if normalized not in {"partial", "blocked", "completed", "failed"}:
            return _clean_text(reason)
    return "未填下一步"


def _union_find_components(records: list[JsonObject]) -> list[list[JsonObject]]:
    by_code = {str(row["code"]): row for row in records if isinstance(row.get("code"), str)}
    parent: dict[str, str] = {code: code for code in by_code}

    def find(code: str) -> str:
        current = parent[code]
        if current != code:
            parent[code] = find(current)
        return parent[code]

    def union(left: str, right: str) -> None:
        left_root = find(left)
        right_root = find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    missing_roots: dict[str, str] = {}
    for code, task in by_code.items():
        owner = _as_object(task.get("owner"))
        if owner is None:
            continue
        prior = owner.get("continued_from")
        if isinstance(prior, str) and prior.strip():
            if prior in by_code:
                union(code, prior)
            else:
                missing_roots.setdefault(prior, code)
                union(code, missing_roots[prior])

    groups: dict[str, list[JsonObject]] = {}
    for code, task in by_code.items():
        groups.setdefault(find(code), []).append(task)
    return list(groups.values())


def build_chains(records: list[JsonObject]) -> list[JsonObject]:
    """Collapse each continuation component to its most recently active task."""
    chains: list[JsonObject] = []
    for members in _union_find_components(records):
        latest = max(members, key=lambda item: (_activity(item), str(item.get("code", ""))))
        owner = _as_object(latest.get("owner")) or {}
        done = _as_object(latest.get("done")) or {}
        code = str(latest.get("code", "查不到"))
        branch = owner.get("branch")
        pr_number = owner.get("pr")
        result = done.get("result")
        if (
            (not isinstance(pr_number, int) or isinstance(pr_number, bool))
            and isinstance(result, str)
            and result.isdecimal()
        ):
            pr_number = int(result)
        chain: JsonObject = {
            "code": code,
            "target": owner.get("goal"),
            "status": _status(latest),
            "next_by": done.get("next_by"),
            "next_step": _next_step(latest),
            "pr": pr_number
            if isinstance(pr_number, int) and not isinstance(pr_number, bool)
            else None,
            "branch": branch if isinstance(branch, str) else None,
            "result": result if isinstance(result, str) else None,
            "last_activity": _stamp(_activity(latest))
            if _activity(latest) != datetime.min.replace(tzinfo=UTC)
            else None,
            "chain_size": len(members),
            "members": members,
            "collapsed_rows": len(members) - 1,
        }
        large_file_items = _large_file_clear_items(members)
        if large_file_items:
            chain["large_file_items"] = large_file_items
        chains.append(chain)
    chains.sort(
        key=lambda item: _parse_time(item.get("last_activity")) or datetime.min.replace(tzinfo=UTC),
        reverse=True,
    )
    return chains


def _large_file_clear_items(members: list[JsonObject]) -> list[JsonObject]:
    """Return recorded clear candidates that still exist as regular files."""
    items: dict[str, JsonObject] = {}
    for member in members:
        owner = _as_object(member.get("owner"))
        done = _as_object(member.get("done"))
        raw_root = owner.get("output_root_path") if owner is not None else None
        raw_files = done.get("large_files") if done is not None else None
        if not isinstance(raw_root, str) or not Path(raw_root).is_absolute():
            continue
        output_root = Path(raw_root)
        scratch_root = next(
            (
                parent
                for parent in output_root.parents
                if parent.name == "_scratch" and parent.parent.name == ".task-data"
            ),
            None,
        )
        if (
            scratch_root is None
            or ".." in output_root.parts
            or output_root.is_symlink()
            or not output_root.is_dir()
        ):
            continue
        current_root = output_root
        safe_root = True
        while True:
            if current_root.is_symlink():
                safe_root = False
                break
            if current_root == scratch_root:
                break
            if current_root.parent == current_root:
                safe_root = False
                break
            current_root = current_root.parent
        if not safe_root:
            continue
        for raw_item in _object_list(raw_files):
            if raw_item.get("classification") != "CLEAR_CANDIDATE" or isinstance(
                raw_item.get("keep_reason"), str
            ):
                continue
            relative = raw_item.get("relative_path")
            if (
                not isinstance(relative, str)
                or not relative
                or relative.startswith("/")
                or "\\" in relative
                or any(part in {"", ".", ".."} for part in relative.split("/"))
            ):
                continue
            candidate = output_root / relative
            if output_root not in candidate.parents:
                continue
            try:
                current = candidate
                safe = True
                while current != output_root:
                    if current.is_symlink():
                        safe = False
                        break
                    current = current.parent
                if not safe:
                    continue
                metadata = candidate.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size < LARGE_FILE_BYTES:
                continue
            absolute = str(candidate.absolute())
            code = member.get("code")
            items[absolute] = {
                "path": absolute,
                "category": "SCRATCH_DELETE_NOW",
                "reason": (
                    f"任務 {code} 的大檔候選；實際釋放量以 msa_delete 預覽為準"
                    if isinstance(code, str)
                    else "任務大檔候選；實際釋放量以 msa_delete 預覽為準"
                ),
                "logical_bytes": metadata.st_size,
                "private_bytes": None,
            }
    return sorted(
        items.values(),
        key=lambda item: (
            cast(int, item["logical_bytes"]),
            str(item["path"]),
        ),
        reverse=True,
    )


def is_mergeable_pr(pr: JsonObject) -> bool:
    if pr.get("state") != "OPEN" or pr.get("mergeable") != "MERGEABLE" or pr.get("isDraft") is True:
        return False
    if pr.get("reviewDecision") in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}:
        return False
    raw_checks = pr.get("statusCheckRollup")
    if not isinstance(raw_checks, list) or not raw_checks:
        return False
    raw_check_items = cast(list[object], raw_checks)
    if not _valid_check_rollup(raw_check_items):
        return False
    checks = _object_list(raw_check_items)
    details_status = pr.get("prDetailsStatus")
    if details_status not in (None, "DETAILED") or pr.get("prDetailsIssue") is not None:
        return False

    raw_pr_head = pr.get("headRefOid")
    if raw_pr_head is not None and (not isinstance(raw_pr_head, str) or not raw_pr_head.strip()):
        return False
    pr_head = raw_pr_head if isinstance(raw_pr_head, str) else None
    pr_head_alias = pr.get("headSha")
    if pr_head_alias is not None and (
        not isinstance(pr_head_alias, str)
        or not pr_head_alias.strip()
        or pr_head is None
        or pr_head_alias != pr_head
    ):
        return False
    if details_status == "DETAILED" and pr_head is None:
        return False
    checks_head = pr.get("checksHeadOid")
    if checks_head is not None and (
        not isinstance(checks_head, str)
        or not checks_head.strip()
        or pr_head is None
        or checks_head != pr_head
    ):
        return False

    for check in checks:
        for field in ("headRefOid", "headSha"):
            check_head = check.get(field)
            if check_head is not None and check_head != pr_head:
                return False
    return all(
        check.get("status") == "COMPLETED" and check.get("conclusion") == "SUCCESS"
        for check in checks
    )


def _pr_repository_number(value: object) -> tuple[str, int] | None:
    if not isinstance(value, dict):
        return None
    row = cast(JsonObject, value)
    number = row.get("number")
    url = row.get("url")
    if (
        not isinstance(number, int)
        or isinstance(number, bool)
        or number < 1
        or not isinstance(url, str)
    ):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    pieces = [piece for piece in parsed.path.split("/") if piece]
    if (
        parsed.scheme != "https"
        or parsed.netloc.casefold() != "github.com"
        or parsed.query
        or parsed.fragment
        or len(pieces) != 4
        or pieces[2] != "pull"
        or not pieces[3].isdecimal()
        or int(pieces[3]) != number
    ):
        return None
    return f"{pieces[0]}/{pieces[1]}".casefold(), number


def _valid_pr_number(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _valid_check_rollup(value: object) -> bool:
    if not isinstance(value, list):
        return False
    for item in cast(list[object], value):
        if not isinstance(item, dict):
            return False
        check = cast(JsonObject, item)
        if not isinstance(check.get("status"), str):
            return False
        conclusion = check.get("conclusion")
        if conclusion is not None and not isinstance(conclusion, str):
            return False
        check_head = check.get("headRefOid")
        alias_head = check.get("headSha")
        for candidate in (check_head, alias_head):
            if candidate is not None and (not isinstance(candidate, str) or not candidate.strip()):
                return False
        if isinstance(check_head, str) and isinstance(alias_head, str) and check_head != alias_head:
            return False
    return True


def _safe_replacement_references(value: object) -> list[JsonObject] | None:
    if not isinstance(value, list):
        return None
    result: list[JsonObject] = []
    for item in cast(list[object], value):
        if not isinstance(item, dict):
            return None
        reference = cast(JsonObject, item)
        relation = reference.get("relation")
        number = reference.get("number")
        repository = reference.get("repository")
        if (
            not isinstance(relation, str)
            or " ".join(relation.casefold().split()) not in {"superseded by", "supersedes"}
            or not _valid_pr_number(number)
            or (repository is not None and not isinstance(repository, str))
        ):
            return None
        result.append(
            {
                "relation": " ".join(relation.casefold().split()),
                "number": number,
                "repository": repository,
            }
        )
    return result


def _normalize_pr(value: object) -> JsonObject | None:
    if not isinstance(value, dict):
        return None
    row = cast(JsonObject, value)
    number = row.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        return None
    body = row.get("body")
    raw_head = row.get("headRefOid")
    alias_head = row.get("headSha")
    raw_checks = row.get("statusCheckRollup")
    has_check_field = "statusCheckRollup" in row and raw_checks is not None
    has_head = isinstance(raw_head, str) and bool(raw_head.strip())
    head_alias_valid = alias_head is None or (
        isinstance(alias_head, str) and bool(alias_head.strip()) and alias_head == raw_head
    )
    checks_valid = has_check_field and _valid_check_rollup(raw_checks)
    identity_valid = _pr_repository_number(row) is not None and has_head and head_alias_valid
    detailed = identity_valid and checks_valid
    safe_existing_references = _safe_replacement_references(row.get("replacementReferences"))
    if isinstance(body, str):
        references = parse_replacement_references(body)
        references_status = "AVAILABLE"
    elif (
        safe_existing_references is not None
        and row.get("replacementReferencesStatus") == "AVAILABLE"
    ):
        references = safe_existing_references
        references_status = "AVAILABLE"
    else:
        references = []
        references_status = "UNKNOWN"
    normalized = {
        key: row.get(key)
        for key in (
            "number",
            "title",
            "url",
            "state",
            "isDraft",
            "mergeable",
            "reviewDecision",
            "statusCheckRollup",
            "headRefName",
            "headRefOid",
            "baseRefName",
            "updatedAt",
            "mergedAt",
            "closedAt",
        )
    } | {
        "checksHeadOid": alias_head if isinstance(alias_head, str) else None,
        "replacementReferences": references,
        "replacementReferencesStatus": references_status,
        "prDetailsStatus": "DETAILED" if detailed else "SUMMARY",
    }
    observed_at = row.get("prDetailObservedAt")
    if isinstance(observed_at, str):
        normalized["prDetailObservedAt"] = observed_at
    if not head_alias_valid:
        normalized["prDetailsIssue"] = "HEAD_IDENTITY_MISMATCH"
    elif has_check_field and not checks_valid:
        normalized["prDetailsIssue"] = "MALFORMED_CHECKS"
    elif "headRefOid" in row and not has_head:
        normalized["prDetailsIssue"] = "HEAD_MISSING_OR_MALFORMED"
    elif _pr_repository_number(row) is None:
        normalized["prDetailsIssue"] = "REPOSITORY_IDENTITY_MISSING"
    return normalized


def _view_pr_details(
    repo_root: Path,
    number: int,
    *,
    expected: JsonObject | None,
    observed_at: datetime,
) -> tuple[JsonObject | None, str | None]:
    try:
        result = subprocess.run(
            ["gh", "pr", "view", str(number), "--json", PR_DETAIL_FIELDS],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=15,
        )
    except subprocess.TimeoutExpired:
        return None, "DETAIL_TIMEOUT"
    except OSError:
        return None, "GH_UNAVAILABLE"
    except subprocess.SubprocessError:
        return None, "DETAIL_QUERY_FAILED"
    if result.returncode != 0:
        error_text = f"{result.stderr}\n{result.stdout}".casefold()
        reason = (
            "RATE_LIMITED"
            if "rate limit" in error_text or "429" in error_text
            else "DETAIL_QUERY_FAILED"
        )
        return None, reason
    try:
        loaded: Any = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None, "DETAIL_INVALID_JSON"
    normalized = _normalize_pr(loaded)
    if normalized is None or normalized.get("number") != number:
        return None, "DETAIL_PR_NUMBER_MISMATCH"
    actual_identity = _pr_repository_number(normalized)
    expected_identity = _pr_repository_number(expected) if expected is not None else None
    if actual_identity is None or (
        expected is not None and (expected_identity is None or actual_identity != expected_identity)
    ):
        return None, "DETAIL_REPOSITORY_IDENTITY_MISMATCH"
    if expected is not None:
        expected_head = expected.get("headRefOid")
        actual_head = normalized.get("headRefOid")
        if isinstance(expected_head, str) and expected_head != actual_head:
            return None, "DETAIL_HEAD_CHANGED"
    normalized["prDetailObservedAt"] = _stamp(observed_at.astimezone(UTC))
    return normalized, None


def _cached_pr_detail(
    current: JsonObject | None,
    cached_prs: list[JsonObject],
    *,
    now: datetime,
) -> tuple[JsonObject | None, str]:
    if current is None or current.get("prDetailsIssue") is not None:
        return None, "CURRENT_SUMMARY_UNAVAILABLE"
    identity = _pr_repository_number(current)
    head = current.get("headRefOid")
    if identity is None or not isinstance(head, str) or not head.strip():
        return None, "CURRENT_IDENTITY_UNAVAILABLE"
    same_number = [
        cached
        for cached in cached_prs
        if isinstance(cached.get("number"), int)
        and not isinstance(cached.get("number"), bool)
        and cached.get("number") == identity[1]
    ]
    if len(same_number) > 1:
        return None, "CACHE_DUPLICATE_NUMBER"
    issue = "CACHE_MISS"
    for cached in cached_prs:
        cached_identity = _pr_repository_number(cached)
        cached_head = cached.get("headRefOid")
        observed = _parse_time(cached.get("prDetailObservedAt"))
        references = _safe_replacement_references(cached.get("replacementReferences"))
        if cached_identity != identity:
            continue
        if cached_head != head:
            issue = "CACHE_HEAD_MISMATCH"
            continue
        if cached.get("updatedAt") != current.get("updatedAt"):
            issue = "CACHE_UPDATED_AT_CHANGED"
            continue
        if (
            cached.get("prDetailsStatus") != "DETAILED"
            or cached.get("replacementReferencesStatus") != "AVAILABLE"
            or references is None
        ):
            issue = "CACHE_NOT_DETAILED"
            continue
        if observed is None:
            issue = "CACHE_AGE_UNKNOWN"
            continue
        age = now.astimezone(UTC) - observed.astimezone(UTC)
        if age < timedelta(0):
            issue = "CACHE_OBSERVED_IN_FUTURE"
            continue
        if age > PR_DETAIL_CACHE_MAX_AGE:
            issue = "CACHE_EXPIRED"
            continue
        merged = dict(cached)
        merged.update(current)
        merged["replacementReferences"] = references
        merged["replacementReferencesStatus"] = "AVAILABLE"
        merged["prDetailObservedAt"] = _stamp(observed.astimezone(UTC))
        current_checks = current.get("statusCheckRollup")
        if current.get("state") == "OPEN":
            if not _valid_check_rollup(current_checks):
                return None, "CURRENT_CHECKS_UNAVAILABLE"
            merged["statusCheckRollup"] = current_checks
            merged["checksHeadOid"] = current.get("checksHeadOid")
            merged["prDetailsStatus"] = "DETAILED"
        elif current.get("state") == "MERGED":
            if isinstance(current_checks, list):
                if not _valid_check_rollup(cast(list[object], current_checks)):
                    return None, "CURRENT_CHECKS_MALFORMED"
                merged["statusCheckRollup"] = current_checks
                merged["checksHeadOid"] = current.get("checksHeadOid")
            elif _valid_check_rollup(cached.get("statusCheckRollup")):
                merged["statusCheckRollup"] = cached.get("statusCheckRollup")
                merged["checksHeadOid"] = cached.get("checksHeadOid")
            else:
                return None, "CACHE_CHECKS_MALFORMED"
            merged["prDetailsStatus"] = "DETAILED"
        else:
            merged["prDetailsStatus"] = "SUMMARY"
        return merged, "CACHE_HIT"
    return None, issue


def fetch_pull_requests(
    repo_root: Path,
    *,
    linked_pr_numbers: list[int] | None = None,
    linked_pr_progress_numbers: list[int] | None = None,
    linked_pr_branches: list[str] | None = None,
    cached_prs: list[JsonObject] | None = None,
    now: datetime | None = None,
    diagnostics: list[JsonObject] | None = None,
) -> tuple[list[JsonObject] | None, str | None]:
    effective_now = now or datetime.now(UTC)

    def query(state: str, fields: str) -> tuple[list[JsonObject] | None, str | None]:
        try:
            result = subprocess.run(
                ["gh", "pr", "list", "--state", state, "--limit", "1000", "--json", fields],
                cwd=repo_root,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=45,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return None, str(exc)
        if result.returncode != 0:
            return None, (
                result.stderr.strip() or result.stdout.strip() or f"gh exited {result.returncode}"
            )
        try:
            loaded: Any = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            return None, f"gh returned invalid JSON: {exc}"
        if not isinstance(loaded, list):
            return None, "gh returned a non-list PR response"
        loaded_rows = cast(list[object], loaded)
        prs: list[JsonObject] = [
            normalized for item in loaded_rows if (normalized := _normalize_pr(item)) is not None
        ]
        if len(prs) != len(loaded_rows):
            return None, "gh returned an incomplete PR list"
        return prs, None

    def query_issue(error: str | None) -> str:
        message = (error or "").casefold()
        if "rate limit" in message or "429" in message:
            return "RATE_LIMITED"
        if "timeout" in message or "timed out" in message:
            return "QUERY_TIMEOUT"
        if "invalid json" in message or "non-list" in message or "incomplete pr list" in message:
            return "MALFORMED_PR_RESPONSE"
        return "PR_LIST_FAILED"

    all_prs, error = query("all", PR_SUMMARY_FIELDS)
    if all_prs is None:
        if diagnostics is not None:
            diagnostics.append(
                {"status": "QUERY_FAILED", "query": "all", "reason": query_issue(error)}
            )
        return None, error
    open_prs, error = query("open", PR_FIELDS)
    if open_prs is None:
        if diagnostics is not None:
            diagnostics.append(
                {"status": "QUERY_FAILED", "query": "open", "reason": query_issue(error)}
            )
        return None, error
    by_number = {
        cast(int, pr["number"]): pr
        for pr in all_prs
        if isinstance(pr.get("number"), int) and not isinstance(pr.get("number"), bool)
    }
    for pr in open_prs:
        number = pr.get("number")
        if isinstance(number, int) and not isinstance(number, bool):
            by_number[number] = pr

    detail_reads: list[int] = []
    cache_hit_numbers: set[int] = set()
    cache_miss_reasons: Counter[str] = Counter()
    detail_failure_reasons: Counter[str] = Counter()
    cache = cached_prs or []
    cached_number_set = {
        cast(int, pr["number"]) for pr in cache if _valid_pr_number(pr.get("number"))
    }
    cache_reasons: dict[int, str] = {}
    for number in cached_number_set:
        current = by_number.get(number)
        if current is None:
            continue
        cached_detail, cache_reason = _cached_pr_detail(current, cache, now=effective_now)
        cache_reasons[number] = cache_reason
        if cached_detail is not None:
            by_number[number] = cached_detail
            cache_hit_numbers.add(number)
        else:
            cache_miss_reasons[cache_reason] += 1

    def add_details(numbers: list[int]) -> None:
        pending: list[int] = []
        for number in numbers:
            if number in detail_reads or len(detail_reads) >= MAX_LINKED_PR_DETAIL_READS:
                continue
            current = by_number.get(number)
            if (
                current is not None
                and current.get("prDetailsStatus") == "DETAILED"
                and current.get("replacementReferencesStatus") == "AVAILABLE"
            ):
                continue
            cached_detail, cache_reason = (
                (current, "CACHE_HIT")
                if number in cache_hit_numbers and current is not None
                else _cached_pr_detail(current, cache, now=effective_now)
                if number not in cache_reasons
                else (None, cache_reasons[number])
            )
            if cached_detail is not None and number not in cache_hit_numbers:
                by_number[number] = cached_detail
                cache_hit_numbers.add(number)
            if number in cache_hit_numbers:
                continue
            if number not in cache_reasons:
                cache_reasons[number] = cache_reason
                cache_miss_reasons[cache_reason] += 1
            detail_reads.append(number)
            pending.append(number)
        if not pending:
            return

        def view(number: int) -> tuple[JsonObject | None, str | None]:
            return _view_pr_details(
                repo_root,
                number,
                expected=by_number.get(number),
                observed_at=effective_now,
            )

        with ThreadPoolExecutor(max_workers=min(4, len(pending))) as executor:
            details = list(executor.map(view, pending))
        for number, (detail, issue) in zip(pending, details, strict=True):
            if detail is not None:
                by_number[number] = detail
                detail_issue = detail.get("prDetailsIssue")
                if isinstance(detail_issue, str):
                    detail_failure_reasons[detail_issue] += 1
            elif number in by_number:
                reason = issue or "DETAIL_NOT_CONFIRMED"
                by_number[number]["prDetailsIssue"] = reason
                detail_failure_reasons[reason] += 1
            else:
                detail_failure_reasons[issue or "DETAIL_NOT_CONFIRMED"] += 1

    branch_matches: dict[str, list[int]] = {}
    requested_branches = set(linked_pr_branches or [])
    if requested_branches:
        for pr in by_number.values():
            branch = pr.get("headRefName")
            number = pr.get("number")
            if (
                isinstance(branch, str)
                and branch in requested_branches
                and isinstance(number, int)
                and not isinstance(number, bool)
            ):
                branch_matches.setdefault(branch, []).append(number)
    branch_numbers = [
        matches[0]
        for branch in linked_pr_branches or []
        if len(matches := branch_matches.get(branch, [])) == 1
    ]

    def unique_numbers(values: list[int] | None) -> list[int]:
        result: list[int] = []
        seen: set[int] = set()
        for number in values or []:
            if _valid_pr_number(number) and number not in seen:
                seen.add(number)
                result.append(number)
        return result

    primary_numbers = unique_numbers(linked_pr_numbers)
    progress_numbers = unique_numbers(linked_pr_progress_numbers)
    branch_numbers = unique_numbers(branch_numbers)
    direct_numbers: list[int] = []
    selected_direct: set[int] = set()

    def take(values: list[int], count: int) -> None:
        for number in values:
            if number in selected_direct or len(direct_numbers) >= MAX_DIRECT_PR_DETAIL_READS:
                continue
            if count <= 0:
                break
            direct_numbers.append(number)
            selected_direct.add(number)
            count -= 1

    take(primary_numbers, 12)
    take(progress_numbers, 4)
    take(branch_numbers, 4)
    for values in (primary_numbers, progress_numbers, branch_numbers):
        take(values, MAX_DIRECT_PR_DETAIL_READS - len(direct_numbers))
    add_details(direct_numbers)
    replacement_numbers = cast(
        list[int],
        _rotated(
            cast(
                list[object],
                sorted(
                    {
                        cast(int, reference["number"])
                        for number in direct_numbers
                        if (pr := by_number.get(number)) is not None
                        for reference in _object_list(pr.get("replacementReferences"))
                        if reference.get("relation") == "superseded by"
                        and isinstance(reference.get("number"), int)
                        and not isinstance(reference.get("number"), bool)
                    }
                ),
            ),
            now=effective_now,
        ),
    )
    add_details(replacement_numbers)

    if diagnostics is not None:
        diagnostics.append(
            {
                "status": "AVAILABLE",
                "observed_at": _stamp(effective_now.astimezone(UTC)),
                "primary_candidates": len(primary_numbers),
                "progress_candidates": len(progress_numbers),
                "branch_candidates": len(branch_numbers),
                "direct_selected": len(direct_numbers),
                "replacement_candidates": len(replacement_numbers),
                "detail_attempts": len(detail_reads),
                "cache_hits": len(cache_hit_numbers),
                "cache_miss_reasons": dict(sorted(cache_miss_reasons.items())),
                "detail_failure_reasons": dict(sorted(detail_failure_reasons.items())),
                "direct_budget": MAX_DIRECT_PR_DETAIL_READS,
                "total_detail_budget": MAX_LINKED_PR_DETAIL_READS,
                "max_parallel": 4,
                "detail_failures": sum(detail_failure_reasons.values()),
                "list_queries": 2,
            }
        )

    prs = list(by_number.values())
    serialized = _json_roundtrip(prs)
    return cast(list[JsonObject], serialized), None


def summarize_reclaim_plan(
    plan: JsonObject, *, observed_at: datetime, plan_path: Path
) -> JsonObject:
    items = _object_list(plan.get("items"))
    groups: dict[str, list[JsonObject]] = {"clear": [], "save_first": [], "retain": []}
    for item in items:
        category = item.get("category")
        key = (
            "clear"
            if category in CLEAR_CATEGORIES
            else "save_first"
            if category in SAVE_CATEGORIES
            else "retain"
        )
        groups[key].append(item)

    summaries: JsonObject = {}
    for key, category_items in groups.items():
        logical_values = [item.get("logical_bytes") for item in category_items]
        private_values = [item.get("private_bytes") for item in category_items]
        logical_total = (
            sum(cast(int, value) for value in logical_values)
            if all(
                isinstance(value, int) and not isinstance(value, bool) for value in logical_values
            )
            else None
        )
        private_total = (
            sum(cast(int, value) for value in private_values)
            if all(
                isinstance(value, int) and not isinstance(value, bool) for value in private_values
            )
            else None
        )
        reason_counts = Counter(str(item.get("reason", "查不到")) for item in category_items)
        selected = sorted(
            category_items,
            key=lambda item: (
                item.get("logical_bytes")
                if isinstance(item.get("logical_bytes"), int)
                and not isinstance(item.get("logical_bytes"), bool)
                else -1,
                str(item.get("path", "")),
            ),
            reverse=True,
        )[:40]
        compact_items = [
            {
                "path": item.get("path"),
                "category": item.get("category"),
                "reason": item.get("reason"),
                "logical_bytes": item.get("logical_bytes"),
                "private_bytes": item.get("private_bytes"),
            }
            for item in selected
        ]
        summaries[key] = {
            "count": len(category_items),
            "logical_bytes": logical_total,
            "private_bytes": private_total,
            "reason_counts": dict(reason_counts.most_common(4)),
            "items": compact_items,
        }

    return cast(
        JsonObject,
        _json_roundtrip(
            {
                "status": _clean_text(plan.get("status"), limit=32),
                "observed_at": _stamp(observed_at),
                "plan_path": str(plan_path),
                "counts": _as_object(plan.get("counts")) or {},
                "owner_list_status": _as_object(plan.get("owner_list_status")) or {},
                "origin_main": plan.get("origin_main"),
                "groups": summaries,
            }
        ),
    )


def _visible_cleanup_summary(
    cleanup: object,
    items: list[JsonObject],
    *,
    statuses: dict[str, JsonObject],
    omitted: dict[str, int],
    main_lag: int | None,
) -> object:
    snapshot = _as_object(cleanup)
    if snapshot is None:
        return cleanup
    observed = _parse_time(snapshot.get("observed_at"))
    plan_path = snapshot.get("plan_path")
    if observed is None or not isinstance(plan_path, str):
        return cleanup
    filtered_plan: JsonObject = {
        "status": snapshot.get("status"),
        "observed_at": snapshot.get("observed_at"),
        "plan_path": plan_path,
        "counts": snapshot.get("counts", {}),
        "owner_list_status": statuses,
        "origin_main": snapshot.get("origin_main"),
        "items": items,
    }
    visible = summarize_reclaim_plan(filtered_plan, observed_at=observed, plan_path=Path(plan_path))
    visible["owner_list_status"] = statuses
    visible["omitted_items"] = omitted
    visible["main_lag"] = main_lag
    return visible


def scan_stale_previews(repo_root: Path) -> list[JsonObject]:
    """Parse the official read-only preview so its project root stays authoritative."""
    script = repo_root / "tools" / "msa_merge.py"
    result = subprocess.run(
        [sys.executable, str(script), "--clean-stale-previews"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or "preview scan failed")
    summary = re.search(
        r"^Stale preview files: (\d+), (\d+) bytes$", result.stdout, flags=re.MULTILINE
    )
    if summary is None:
        raise RuntimeError("official preview output has no stale-file summary")
    rows: list[JsonObject] = []
    stale_bytes = 0
    for line in result.stdout.splitlines():
        match = re.match(r"^STALE (.*) \((\d+) bytes\): (.*)$", line)
        if match is not None:
            size = int(match.group(2))
            rows.append(
                {
                    "path": match.group(1),
                    "size": size,
                    "reason": match.group(3),
                }
            )
            stale_bytes += size
    if len(rows) != int(summary.group(1)) or stale_bytes != int(summary.group(2)):
        raise RuntimeError("official preview output rows disagree with its stale-file summary")
    return rows


def cleanup_refresh_due(cleanup: object, now: datetime) -> bool:
    cleanup_obj = _as_object(cleanup)
    if cleanup_obj is None:
        return True
    observed = _parse_time(cleanup_obj.get("observed_at"))
    if observed is None:
        return True
    age = now.astimezone(UTC) - observed
    return age < timedelta(0) or age > FULL_SCAN_AGE


def cleanup_is_expired(cleanup: object, now: datetime) -> bool:
    cleanup_obj = _as_object(cleanup)
    observed = _parse_time(cleanup_obj.get("observed_at")) if cleanup_obj is not None else None
    if observed is None:
        return True
    age = now.astimezone(UTC) - observed
    return age < timedelta(0) or age > STALE_SCAN_AGE


def cleanup_freshness_label(cleanup: object, now: datetime, *, refresh_failed: bool) -> str:
    cleanup_obj = _as_object(cleanup) if cleanup is not None else None
    observed = _parse_time(cleanup_obj.get("observed_at")) if cleanup_obj is not None else None
    if observed is None:
        freshness = "查不到（需要重新盤點）"
    else:
        age = now.astimezone(UTC) - observed
        if age < timedelta(0):
            freshness = "時間無效（盤點時間在未來）"
        elif age > STALE_SCAN_AGE:
            freshness = "過期（超過 36 小時）"
        elif age > FULL_SCAN_AGE:
            freshness = "待刷新（超過 20 小時）"
        else:
            freshness = "20 小時內"
    prefix = "最近刷新失敗；舊快照保留。" if refresh_failed else ""
    if cleanup_obj is not None and cleanup_obj.get("status") == "PARTIAL":
        prefix += "盤點部分完成。"
    return f"{prefix}{freshness}"


def next_scheduled_update(now: datetime) -> datetime | None:
    """Return the next known ledger schedule time in Asia/Taipei."""
    if now.tzinfo is None or now.utcoffset() is None:
        return None
    local_now = now.astimezone(TAIPEI)
    daily_hours = (2, 6, 18, 20, 22)
    for day_offset in range(8):
        day = local_now.date() + timedelta(days=day_offset)
        daytime_hours = range(9, 18) if day.weekday() < 5 else (9, 11, 13, 15, 17)
        for hour in sorted((*daily_hours, *daytime_hours)):
            scheduled = datetime.combine(day, datetime_time(hour=hour), tzinfo=TAIPEI)
            if scheduled > local_now:
                return scheduled
    return None


def schedule_notice(now: datetime) -> str:
    scheduled = next_scheduled_update(now)
    if scheduled is None:
        return "排程時間無法判定；請依最新排程確認更新狀態。"
    return (
        f"下次排程：{scheduled.strftime('%m-%d %H:%M')} 台北時間；"
        "逾預定時間 1 小時仍未更新，請查排程。"
    )


def evaluate_space_alerts(
    previous: object, *, now: datetime, free_bytes: int
) -> tuple[JsonObject, list[str]]:
    state = _as_object(previous) or {}
    raw_active = state.get("active")
    active: set[str] = (
        {item for item in cast(list[object], raw_active) if isinstance(item, str)}
        if isinstance(raw_active, list)
        else set()
    )
    if free_bytes >= ALERT_RESET_BYTES:
        active.clear()

    raw_samples = state.get("disk_samples")
    samples = _object_list(raw_samples)
    current = {"at": _stamp(now), "free_bytes": free_bytes}
    recent_samples = [
        item
        for item in samples
        if (sample_time := _parse_time(item.get("at"))) is not None
        and timedelta(0) <= now.astimezone(UTC) - sample_time <= timedelta(hours=1)
        and isinstance(item.get("free_bytes"), int)
        and not isinstance(item.get("free_bytes"), bool)
    ]
    baseline = max(
        recent_samples,
        key=lambda item: cast(int, item.get("free_bytes")),
        default=None,
    )

    new_alerts: list[str] = []
    if free_bytes < 5 * GIB and "urgent-space" not in active:
        active.update({"low-space", "urgent-space"})
        new_alerts.append(f"緊急：可用空間 {_human_bytes(free_bytes)}，低於 5 GiB")
    elif free_bytes < 10 * GIB and "low-space" not in active:
        active.add("low-space")
        new_alerts.append(f"提醒：可用空間 {_human_bytes(free_bytes)}，低於 10 GiB")

    prior_bytes = baseline.get("free_bytes") if baseline is not None else None
    if (
        isinstance(prior_bytes, int)
        and not isinstance(prior_bytes, bool)
        and prior_bytes - free_bytes >= 3 * GIB
        and "rapid-drop" not in active
    ):
        active.add("rapid-drop")
        new_alerts.append("提醒：一小時內可用空間減少至少 3 GiB")

    next_samples = [*samples, current]
    cutoff = now.astimezone(UTC) - timedelta(hours=1)
    next_samples = [
        item
        for item in next_samples
        if (sample_time := _parse_time(item.get("at"))) is not None and sample_time >= cutoff
    ][-4:]
    return {"active": sorted(active), "disk_samples": next_samples}, new_alerts


def _pr_text(
    task: JsonObject, by_number: dict[int, JsonObject], by_branch: dict[str, JsonObject]
) -> str:
    number = task.get("pr")
    linked_open_number = task.get("open_pr_number")
    if (
        number is None
        and isinstance(linked_open_number, int)
        and not isinstance(linked_open_number, bool)
    ):
        number = linked_open_number
    pr: JsonObject | None = (
        by_number.get(number) if isinstance(number, int) and not isinstance(number, bool) else None
    )
    branch = task.get("branch")
    if number is None and isinstance(branch, str):
        pr = by_branch.get(branch)
    if pr is None:
        return "無 PR" if number is None and not branch else "查不到"
    value = pr.get("number")
    url = pr.get("url")
    state = pr.get("state")
    if isinstance(value, int) and isinstance(url, str) and url.startswith("https://"):
        return f"[#{value}]({url}) {_clean_text(state, limit=24)}"
    return f"#{value} {_clean_text(state, limit=24)}"


def _command_for_item(item: JsonObject, repo_root: Path) -> str:
    path = item.get("path")
    if not isinstance(path, str) or not path:
        return "查不到"
    python = repo_root / ".venv" / "bin" / "python"
    if item.get("category") in SAVE_CATEGORIES:
        tool = repo_root / "tools" / "msa_worktree_salvage.py"
        return shlex.join([str(python), str(tool), "preview"])
    tool = repo_root / "tools" / "msa_delete.py"
    return shlex.join([str(python), str(tool), path])


def _worktree_branches(repo_root: Path) -> dict[str, str]:
    """Read Git's registered path/branch mapping without accessing individual worktrees."""
    if not (repo_root / ".git").exists():
        return {}
    try:
        raw = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "--no-optional-locks",
                "worktree",
                "list",
                "--porcelain",
                "-z",
            ],
            cwd=repo_root,
            capture_output=True,
            check=True,
            timeout=5,
        ).stdout.decode()
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return {}
    branches: dict[str, str] = {}
    for record in raw.split("\0\0"):
        fields = record.split("\0")
        if not fields[0].startswith("worktree "):
            continue
        directory = fields[0].removeprefix("worktree ")
        if directory == str(repo_root):
            continue
        for field in fields[1:]:
            if field.startswith("branch refs/heads/"):
                branches[directory] = field.removeprefix("branch refs/heads/")
    return branches


def _current_main(repo_root: Path) -> str | None:
    try:
        refs = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "--no-optional-locks",
                "rev-parse",
                "refs/remotes/origin/main",
            ],
            cwd=repo_root,
            text=True,
            capture_output=True,
            check=True,
            timeout=5,
        ).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return None
    return refs[0] if len(refs) == 1 else None


def _main_lag(repo_root: Path, recorded: object) -> int | None:
    if not isinstance(recorded, str) or re.fullmatch(r"[0-9a-fA-F]{40,64}", recorded) is None:
        return None
    current = _current_main(repo_root)
    if current is None:
        return None
    if current == recorded:
        return 0
    try:
        ancestor = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "--no-optional-locks",
                "merge-base",
                "--is-ancestor",
                recorded,
                current,
            ],
            cwd=repo_root,
            capture_output=True,
            check=False,
            timeout=10,
        )
        if ancestor.returncode != 0:
            return None
        distance = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "--no-optional-locks",
                "rev-list",
                "--count",
                f"{recorded}..{current}",
            ],
            cwd=repo_root,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return int(distance) if distance.isdecimal() else None


def _worktree_heads(repo_root: Path) -> dict[str, str] | None:
    try:
        result = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "--no-optional-locks",
                "worktree",
                "list",
                "--porcelain",
            ],
            cwd=repo_root,
            text=True,
            capture_output=True,
            check=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    heads: dict[str, str] = {}
    for block in result.stdout.strip().split("\n\n"):
        fields = block.splitlines()
        if not fields or not fields[0].startswith("worktree "):
            continue
        path = os.path.normpath(fields[0].removeprefix("worktree "))
        head = next(
            (field.removeprefix("HEAD ") for field in fields[1:] if field.startswith("HEAD ")),
            None,
        )
        if isinstance(head, str) and re.fullmatch(r"[0-9a-fA-F]{40,64}", head):
            heads[path] = head
    return heads


def _item_path_kind(mode: int) -> str:
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISDIR(mode):
        return "directory"
    return "other"


def _disabled_list_statuses(reason: str) -> dict[str, JsonObject]:
    return {name: {"status": "disabled", "reason": reason} for name in LIST_CATEGORIES}


def _load_plan_inventory(
    cleanup: object, repo_root: Path, scratch_root: Path, now: datetime
) -> tuple[list[JsonObject], str, dict[str, JsonObject], dict[str, int], int | None]:
    snapshot = _as_object(cleanup) or {}
    snapshot_statuses = _as_object(snapshot.get("owner_list_status"))

    def rejected(
        reason: str,
    ) -> tuple[list[JsonObject], str, dict[str, JsonObject], dict[str, int], int | None]:
        return [], reason, _disabled_list_statuses(reason), {}, None

    directory = snapshot.get("plan_path")
    if not isinstance(directory, str) or not directory:
        return rejected("缺盤點")
    path = Path(directory) / "plan.json"
    try:
        if (
            not path.is_absolute()
            or not path.is_relative_to(scratch_root)
            or path.resolve(strict=True) != path
            or not path.is_file()
            or path.stat().st_size > 32 * 1024**2
        ):
            return rejected("盤點來源未確認")
    except (OSError, RuntimeError, ValueError):
        return rejected("盤點無法讀取")
    plan, _ = _read_object(path)
    if not plan or plan.get("project_root") != str(repo_root):
        return rejected("盤點專案不符")
    raw = plan.get("items")
    items = _object_list(raw)
    if not isinstance(raw, list) or len(items) != len(cast(list[object], raw)):
        return rejected("盤點格式不符")
    status = plan.get("status")
    failures = plan.get("failures")
    expected_exit = 0 if status == "COMPLETE" else 2 if status == "PARTIAL" else None
    if (
        status not in {"COMPLETE", "PARTIAL"}
        or plan.get("format_version") != 2
        or snapshot.get("status") != status
        or plan.get("exit_code") != expected_exit
        or not isinstance(failures, list)
        or (status == "COMPLETE" and failures)
        or (status == "PARTIAL" and not failures)
        or any(not isinstance(failure, dict) for failure in cast(list[object], failures))
        or plan.get("scratch_only") is not False
    ):
        return rejected("盤點格式不符")
    observed = _parse_time(plan.get("observed_at"))
    if (
        observed is None
        or observed > now
        or cleanup_is_expired(plan, now)
        or cleanup_is_expired(snapshot, now)
        or _parse_time(snapshot.get("observed_at")) != observed
    ):
        return rejected("盤點已過期或時間不符")

    raw_statuses = _as_object(plan.get("owner_list_status"))
    if raw_statuses is None:
        return rejected("清單狀態未記錄")
    if snapshot_statuses is None or _json_roundtrip(snapshot_statuses) != _json_roundtrip(
        raw_statuses
    ):
        return rejected("清單狀態與盤點不符")
    statuses: dict[str, JsonObject] = {}
    for name in LIST_CATEGORIES:
        entry = _as_object(raw_statuses.get(name))
        if entry is None or entry.get("status") not in {"available", "disabled"}:
            statuses[name] = {"status": "disabled", "reason": "清單狀態無法確認"}
        elif entry.get("status") == "disabled":
            reason = entry.get("reason")
            statuses[name] = {
                "status": "disabled",
                "reason": (
                    reason if isinstance(reason, str) and reason.strip() else "來源失敗原因查不清"
                ),
            }
        else:
            statuses[name] = {"status": "available", "reason": None}

    recorded_main = plan.get("origin_main")
    main_lag = _main_lag(repo_root, recorded_main)
    if main_lag is None:
        return rejected("盤點主線版本無法對照")

    category_lists = {
        category: name for name, categories in LIST_CATEGORIES.items() for category in categories
    }
    candidates = [
        item
        for item in items
        if category_lists.get(str(item.get("category"))) in statuses
        and statuses[category_lists[str(item.get("category"))]].get("status") == "available"
    ]
    path_counts = Counter(
        path for item in candidates if isinstance((path := item.get("path")), str)
    )
    duplicate_paths = {path for path, count in path_counts.items() if count > 1}
    needs_heads = any(item.get("category") in WORKTREE_CATEGORIES for item in candidates)
    current_heads = _worktree_heads(repo_root) if needs_heads else {}
    omitted: Counter[str] = Counter()
    visible: list[JsonObject] = []
    observed_ns = int(observed.timestamp() * 1_000_000_000)
    for item in candidates:
        raw_path = item.get("path")
        if isinstance(raw_path, str) and raw_path in duplicate_paths:
            omitted["盤點路徑重複"] += 1
            continue
        raw_kind = item.get("path_kind")
        raw_mtime = item.get("path_mtime_ns")
        if (
            not isinstance(raw_path, str)
            or not Path(raw_path).is_absolute()
            or ".." in Path(raw_path).parts
            or raw_kind not in {"file", "directory", "symlink", "other"}
            or not isinstance(raw_mtime, int)
            or isinstance(raw_mtime, bool)
        ):
            omitted["盤點未保存路徑識別資料"] += 1
            continue
        try:
            metadata = Path(raw_path).lstat()
        except FileNotFoundError:
            omitted["路徑已不存在"] += 1
            continue
        except OSError:
            omitted["路徑查不清"] += 1
            continue
        if _item_path_kind(metadata.st_mode) != raw_kind:
            omitted["路徑類型已改變"] += 1
            continue
        if raw_mtime > observed_ns or metadata.st_mtime_ns > observed_ns:
            omitted["修改時間晚於盤點"] += 1
            continue
        if metadata.st_mtime_ns != raw_mtime:
            omitted["路徑修改時間已改變"] += 1
            continue
        if item.get("category") in WORKTREE_CATEGORIES:
            expected_head = item.get("head")
            current_head = current_heads.get(os.path.normpath(raw_path)) if current_heads else None
            if not isinstance(expected_head, str) or current_head is None:
                omitted["工作樹 HEAD 查不清"] += 1
                continue
            if expected_head != current_head:
                omitted["工作樹 HEAD 已改變"] += 1
                continue
        visible.append(item)

    list_counts: Counter[str] = Counter(
        category_lists.get(str(item.get("category")), "") for item in visible
    )
    for name in statuses:
        statuses[name]["item_count"] = (
            list_counts[name] if statuses[name].get("status") == "available" else None
        )
    return visible, "", statuses, dict(omitted), main_lag


def load_plan_items(
    cleanup: object, repo_root: Path, scratch_root: Path, now: datetime
) -> tuple[list[JsonObject], str]:
    """Rejoin the original inventory, never the cached top 40 or instructions."""
    items, issue, _statuses, _omitted, _main_lag = _load_plan_inventory(
        cleanup, repo_root, scratch_root, now
    )
    return items, issue


def _result_display(value: object, *, repo_root: Path, ledger_dir: Path) -> str:
    if not isinstance(value, str) or not value.strip():
        return "查不到"
    candidate = Path(value)
    scratch_root = repo_root / ".task-data" / "_scratch"
    if candidate.is_absolute() and candidate.resolve(strict=False).is_relative_to(
        scratch_root.resolve(strict=False)
    ):
        relative = os.path.relpath(candidate, ledger_dir)
        label = _md(candidate.name, limit=80)
        return f"[{label}]({quote(relative, safe='/._-')})"
    return _md(value, limit=110)


def render_page(
    *,
    now: datetime,
    free_bytes: int | None,
    records: list[JsonObject],
    task_count: int,
    legacy_no_done_count: int,
    scan_issues: list[str],
    legacy_no_owner_count: int = 0,
    prs: list[JsonObject] | None,
    pr_snapshot_at: object,
    pr_stale: bool,
    cleanup: object,
    repo_root: Path,
    ledger_dir: Path,
    current_free_bytes: int | None = None,
    resources: list[JsonObject] | None = None,
    plan_issue: str = "盤點未核對",
    weekly: object = None,
    stale_previews: list[JsonObject] | None = None,
    preview_scan_failed: bool = False,
    cleanup_refresh_failed: bool = False,
) -> str:
    current_minute = _display_bucket(now)
    cleanup_obj = _as_object(cleanup)
    cleanup_groups = _as_object(cleanup_obj.get("groups")) if cleanup_obj is not None else None
    cleanup_at = cleanup_obj.get("observed_at") if cleanup_obj is not None else None
    cleanup_time = _parse_time(cleanup_at)
    cleanup_text = (
        f"{_display_stamp(cleanup_at)}；" if cleanup_time is not None else ""
    ) + cleanup_freshness_label(cleanup, now, refresh_failed=cleanup_refresh_failed)
    if pr_stale:
        pr_source = (
            f"沿用快照 {_display_stamp(pr_snapshot_at)}；狀態未更新"
            if pr_snapshot_at
            else "查不到；狀態未更新"
        )
    else:
        pr_source = "已讀"
    lines = [
        "# MSA 總表：待你處理、交接、待清理",
        "",
        (
            f"更新時間：{current_minute.strftime('%Y-%m-%d %H:%M %Z')}；"
            f"可用空間：{_human_bytes(free_bytes)}（5 分鐘內快照）；"
            f"{schedule_notice(now)}"
        ),
        (
            f"資料來源：run-guard={'部分讀取' if scan_issues else '已讀'}（{task_count} 個代號）；"
            f"GitHub PR={pr_source}；回收盤點={cleanup_text}。"
        ),
        "",
    ]

    space_for_preview_trigger = current_free_bytes if current_free_bytes is not None else free_bytes
    low_space = (
        isinstance(space_for_preview_trigger, int)
        and not isinstance(space_for_preview_trigger, bool)
        and space_for_preview_trigger < 5 * GIB
    )
    if preview_scan_failed or (low_space and stale_previews is None) or stale_previews:
        lines.extend(
            ["", "## 現在就能清的空間", "只列工具判定為已死的匯入預覽；總表不會執行清理。"]
        )
        if preview_scan_failed or stale_previews is None:
            lines.append("- 匯入預覽：查不到。")
        elif not stale_previews:
            lines.append("- 已死的匯入預覽：0 個。")
        else:
            total = 0
            for item in stale_previews:
                size = item.get("size")
                if isinstance(size, int) and not isinstance(size, bool):
                    total += size
            lines.append(
                f"- 已死的匯入預覽：{len(stale_previews)} 個，合計 {_human_bytes(total)}。"
            )
            for item in stale_previews:
                lines.append(
                    f"- STALE `{_md(item.get('path'), limit=240)}` · "
                    f"{_human_bytes(item.get('size'))} · {_md(item.get('reason'), limit=140)}"
                )
            preview_command = (
                f"cd {shlex.quote(str(repo_root))} && "
                f"{shlex.quote(str(repo_root / '.venv' / 'bin' / 'python'))} "
                "tools/msa_merge.py --clean-stale-previews"
            )
            lines.append(f"- 官方預覽指令：`{preview_command}`")
            lines.append(
                f"- Owner 確認清理指令：`{preview_command} --execute`"
                "（工具會要求輸入 y；本頁不執行）。"
            )

    lines.append("## 待你處理")

    merged_prs = prs or []
    ready_prs = sorted(
        (pr for pr in merged_prs if not pr_stale and is_mergeable_pr(pr)),
        key=lambda item: cast(int, item.get("number", 0)),
    )
    owner_actions = [
        row
        for row in records
        if isinstance(row.get("next_by"), str) and cast(str, row["next_by"]).casefold() == "owner"
    ]
    if owner_actions:
        lines.append("**交由 Owner 的下一步**")
        for row in owner_actions[:12]:
            lines.append(
                f"- `{_md(row.get('code'), limit=72)}`："
                f"{_md(row.get('target'))}；{_md(row.get('next_step'))}；"
                f"成果：`{_md(row.get('result'), limit=110)}`"
            )
        if len(owner_actions) > 12:
            lines.append(f"- 另有 {len(owner_actions) - 12} 筆 Owner 下一步。")
    else:
        lines.append("- Owner 下一步：0 筆。")

    blocked_rows = [
        row
        for row in records
        if isinstance(row.get("status"), str)
        and cast(str, row["status"]).strip().casefold() == "blocked"
    ]
    if blocked_rows:
        lines.append("**BLOCKED 負責人與下一步**")
        for row in blocked_rows[:12]:
            next_by = row.get("next_by")
            if isinstance(next_by, str) and next_by.strip():
                normalized_next_by = next_by.strip().casefold()
                if normalized_next_by == "owner":
                    responsible = "Owner"
                elif normalized_next_by == "agent":
                    responsible = "Agent"
                elif normalized_next_by in {"unassigned", "none"}:
                    responsible = "未指派"
                else:
                    responsible = _clean_text(next_by, limit=32)
            else:
                responsible = "UNKNOWN（未指定）"

            next_step = row.get("next_step")
            if not isinstance(next_step, str) or not next_step.strip():
                next_step_text = "UNKNOWN（未提供下一步）"
            elif next_step.strip().casefold() == "未填下一步":
                next_step_text = "缺少可執行下一步（原值：未填下一步）"
            elif next_step.strip().casefold() == "查不到":
                next_step_text = "UNKNOWN（來源查不清）"
            else:
                next_step_text = _clean_text(next_step, limit=100)
            lines.append(
                f"- `{_md(row.get('code'), limit=72)}`：負責 `{responsible}`；"
                f"下一步：{_md(next_step_text)}。"
            )
        if len(blocked_rows) > 12:
            lines.append(f"- 另有 {len(blocked_rows) - 12} 筆 BLOCKED 診斷。")

    if ready_prs:
        lines.append("**可合併 PR**")
        for pr in ready_prs[:12]:
            number = pr.get("number")
            title = _md(pr.get("title"), limit=100)
            url = pr.get("url")
            if isinstance(number, int) and isinstance(url, str) and url.startswith("https://"):
                lines.append(f"- [#{number} {title}]({url})")
            else:
                lines.append(f"- #{number} {title}")
        if len(ready_prs) > 12:
            lines.append(f"- 另有 {len(ready_prs) - 12} 筆可合併 PR。")
    elif pr_stale or prs is None:
        lines.append("- 可合併 PR：未知，請等狀態更新。")
    else:
        lines.append("- 可合併 PR：0 筆；需 PR 可合併且所有已列檢查成功。")

    # A rejected inventory must not leave cached delete candidates visible.  The
    # caller may still hold a compact summary from the last successful scan.
    clear_group = (
        _as_object(cleanup_groups.get("clear"))
        if cleanup_groups is not None and not plan_issue
        else None
    )
    plan_clear_list = _object_list(clear_group.get("items")) if clear_group is not None else []
    clear_list = plan_clear_list
    plan_clear_count = clear_group.get("count") if clear_group is not None else None
    clear_count = plan_clear_count
    clear_items_to_show = clear_list[:20]
    if isinstance(clear_count, int) and not isinstance(clear_count, bool):
        clear_items_to_show = clear_list[: max(0, min(clear_count, 20))]
        clear_extra = max(0, clear_count - len(clear_items_to_show))
    else:
        clear_extra = 0
    lines.append("**可清理清單**（[msa_delete 預覽工具](../../../tools/msa_delete.py)）")
    if plan_issue:
        lines.append(f"- {plan_issue}，暫停列出候選與預覽指令。")
    list_statuses = (
        _disabled_list_statuses(plan_issue)
        if plan_issue
        else _as_object(cleanup_obj.get("owner_list_status"))
        if cleanup_obj is not None
        else None
    )
    list_titles = {
        "stale_previews": "已死預覽",
        "backups": "備份",
        "clones": "複本",
        "worktrees": "工作樹",
        "scratch": "暫存資料夾",
        "salvage": "工作樹保存",
    }
    for name, title in list_titles.items():
        status = _as_object(list_statuses.get(name)) if list_statuses is not None else None
        if status is None or status.get("status") != "available":
            reason = status.get("reason") if status is not None else plan_issue or "清單狀態未記錄"
            lines.append(f"- {title}清單停用：{_md(reason, limit=180)}。")
        else:
            count = status.get("item_count")
            count_text = (
                str(count) if isinstance(count, int) and not isinstance(count, bool) else "查不到"
            )
            lines.append(f"- {title}清單可列 {count_text} 項。")
    if isinstance(clear_count, int) and clear_count == 0:
        lines.append("- 0 筆。")
    elif isinstance(clear_count, int):
        for item in clear_items_to_show:
            path = _md(item.get("path"), limit=1000)
            reason = _md(item.get("reason"), limit=100)
            lines.append(
                f"- `{path}`；{_human_bytes(item.get('logical_bytes'))} 邏輯大小；"
                f"{reason}；預覽：`{_command_for_item(item, repo_root)}`"
            )
        if clear_extra:
            lines.append(f"- 另有 {clear_extra} 筆，完整項目見原盤點與 Owner 指令。")
    else:
        lines.append("- 查不到；不判定可清。")

    lines.append("**任務資源**（[完整清單與交接資料](state.json)）")
    lines.append(
        "結案自動登記輸出。`--finish` 可重複加 `--review-path` 指定程式相對檔名或暫存絕對路徑。"
    )
    labels = {
        "PREVIEW_ONLY": "待預覽",
        "CODE_REVIEW": "程式碼只走 PR",
        "SAVE_FIRST": "先保存",
        "HOLD": "保留",
    }
    rows = resources or []
    counts = Counter(row.get("status") for row in rows)
    lines.append("- " + "、".join(f"{label} {counts[key]}" for key, label in labels.items()))
    for key, label in labels.items():
        for row in [r for r in rows if r.get("status") == key][:3]:
            lines.append(
                f"- {label} · {_md(row.get('code'))} · `{_md(row.get('path'), limit=240)}`"
                f" · {_md(row.get('reason'))}"
            )

    summary = _as_object(weekly)
    if summary:
        lines.append(
            f"- 近七日有活動 {summary.get('chains')} 條交接鏈，"
            f"完成 {summary.get('completed', '查不到')}，阻塞或失敗 {summary.get('blocked')}。"
        )
    lines.extend(["", "## 已由後續代號接手（近三日）"])
    handed_off = [
        (row.get("code"), handoff)
        for row in records
        for handoff in _object_list(row.get("handed_off"))
    ]
    if not handed_off:
        lines.append("- 近三日符合條件：0 筆。")
    else:
        handoff_limit = 12
        lines.append(f"- 近三日符合條件：{len(handed_off)} 筆；列出前 {handoff_limit} 筆。")
        for chain_code, handoff in handed_off[:handoff_limit]:
            successors = handoff.get("to")
            target_codes = (
                "、".join(_md(value, limit=72) for value in cast(list[object], successors))
                if isinstance(successors, list)
                else "查不到"
            )
            lines.append(
                f"- `{_md(handoff.get('from'), limit=72)}` → `{target_codes}` "
                f"（交接鏈 `{_md(chain_code, limit=72)}`）。"
            )
        if len(handed_off) > handoff_limit:
            lines.append(f"- 另有 {len(handed_off) - handoff_limit} 筆，完整清單見 state.json。")

    merged_without_done = [row for row in records if row.get("live_status") == "PR 已合併但沒結案"]
    if merged_without_done:
        lines.extend(["", "## PR 已合併但沒結案"])
        for row in merged_without_done:
            number = row.get("merged_pr_number")
            if isinstance(number, int) and not isinstance(number, bool):
                pr_text = f"#{number}"
            else:
                pr_text = "查不到"
            lines.append(
                f"- `{_md(row.get('code'), limit=72)}`；PR {pr_text} 已合併，"
                "run-guard 尚未寫 DONE；若需接手，使用新代號加 "
                f"`--continue-of {_md(row.get('code'), limit=72)}`。"
            )

    lines.extend(["", "## 中斷未接手"])
    interrupted = [row for row in records if row.get("interrupted_unclaimed") is True]
    if not interrupted:
        lines.append("- 近三日符合條件：0 筆。")
    else:
        for row in interrupted:
            lines.append(
                f"- `{_md(row.get('code'), limit=72)}`；最後寫檔："
                f"{_display_stamp(row.get('last_write'))}；progress.md："
                f"{_md(row.get('progress_last_line'))}；接手："
                f"{_md(row.get('handoff_method'), limit=180)}。"
            )
    lines.extend(
        [
            "",
            "## 交接",
            "| 目標 | 狀態 | 下一步 | PR | 成果位置 | 最後活動 |",
            "|---|---|---|---|---|---|",
        ]
    )
    if not records:
        lines.append("| 查不到 | 查不到 | 查不到 | 查不到 | 查不到 | 查不到 |")
    else:
        pr_numbers, pr_branches = pr_lookup(merged_prs)
        for row in records[:30]:
            target = _md(row.get("target") or row.get("code"), limit=72)
            status = _md(row.get("live_status") or row.get("status"), limit=32)
            next_step = _md(row.get("next_step"), limit=84)
            pr_text = _pr_text(row, pr_numbers, pr_branches)
            result = _result_display(row.get("result"), repo_root=repo_root, ledger_dir=ledger_dir)
            last = _display_stamp(row.get("last_activity"))
            lines.append(f"| {target} | {status} | {next_step} | {pr_text} | {result} | {last} |")
        if len(records) > 30:
            lines.append(f"| 另有 {len(records) - 30} 筆 | 只顯示每條鏈最新一列 | | | | |")

    lines.extend(["", "## 待清理", "盤點資料僅供 Owner 審核；頁面不執行刪除。"])
    lines.append(f"盤點時間：{cleanup_text}。")
    if cleanup_obj is not None:
        recorded_main = cleanup_obj.get("origin_main")
        main_lag = cleanup_obj.get("main_lag")
        if isinstance(recorded_main, str):
            lag_text = (
                str(main_lag)
                if isinstance(main_lag, int) and not isinstance(main_lag, bool)
                else "查不清"
            )
            lines.append(
                f"盤點用主線版本：`{_md(recorded_main, limit=64)}`；目前落後 {lag_text} 個提交。"
            )
        omitted = _as_object(cleanup_obj.get("omitted_items"))
        if omitted:
            total_omitted = sum(
                value
                for value in omitted.values()
                if isinstance(value, int) and not isinstance(value, bool)
            )
            reason_text = "；".join(
                f"{_md(reason, limit=100)} {count} 項"
                for reason, count in omitted.items()
                if isinstance(count, int) and not isinstance(count, bool)
            )
            lines.append(f"逐項核對後不列出 {total_omitted} 項：{reason_text}。")
    if cleanup_groups is not None:
        for key, title in (
            ("clear", "原盤點候選（須重新預覽）"),
            ("save_first", "要先保存"),
            ("retain", "保留"),
        ):
            group = _as_object(cleanup_groups.get(key))
            if group is None:
                lines.append(f"- {title}：查不到。")
                continue
            count = group.get("count")
            reasons = group.get("reason_counts")
            reason_text = (
                "; ".join(
                    f"{_md(reason, limit=70)} ({number})"
                    for reason, number in cast(dict[str, object], reasons).items()
                    if isinstance(number, int)
                )
                if isinstance(reasons, dict)
                else "原因查不到"
            )
            private_text = _human_bytes(group.get("private_bytes"))
            logical_text = _human_bytes(group.get("logical_bytes"))
            physical_note = (
                "" if private_text != "查不到" else "；private_bytes 未知，邏輯大小不等於可釋放空間"
            )
            lines.append(
                f"- {title}：{count if isinstance(count, int) else '查不到'} 筆；"
                f"邏輯大小 {logical_text}；可釋放估算 {private_text}{physical_note}；"
                f"原因：{reason_text}。"
            )
    else:
        lines.append("- 可清、要先保存、保留：查不到，不判定為可清。")
    plan_path = cleanup_obj.get("plan_path") if cleanup_obj is not None else None
    if cleanup_obj is not None and isinstance(plan_path, str) and not plan_issue:
        omitted = _as_object(cleanup_obj.get("omitted_items")) or {}
        omitted_count = sum(
            value
            for value in omitted.values()
            if isinstance(value, int) and not isinstance(value, bool)
        )
        if omitted_count:
            lines.append(f"逐項核對已撤下 {omitted_count} 項；不連結含舊路徑的盤點指令。")
        else:
            commands = Path(plan_path) / "owner_commands.md"
            try:
                link = os.path.relpath(commands, ledger_dir)
            except ValueError:
                link = str(commands)
            lines.append(f"原盤點與 Owner 指令：[owner_commands.md]({quote(link)})。")

    lines.extend(
        [
            "",
            "## 空間提醒",
            (
                "- 低於 10 GiB 提醒；低於 5 GiB 緊急；一小時內減少至少 3 GiB 提醒。"
                "相同提醒只報一次，可用空間回到 12 GiB 以上解除。"
            ),
            f"- 目前可用：{_human_bytes(free_bytes)}。",
            "",
            f"掃描完整性：{len(scan_issues)} 個 run-guard 資料問題；代號總數 {task_count}；",
            f"舊格式紀錄 {legacy_no_owner_count} 個；",
            f"交接鏈 {len(records)} 條；合併列 {_collapsed_count(records)} 條。",
            f"2026-12-21 前未有 DONE 的歷史紀錄：{legacy_no_done_count} 筆，不能推定仍在執行。",
        ]
    )
    large_file_examples: dict[str, JsonObject] = {}
    for row in records:
        for item in _object_list(row.get("large_file_items")):
            path = item.get("path")
            if isinstance(path, str):
                large_file_examples[path] = item
    if large_file_examples:
        lines.extend(["", "## 大型檔案參考（操作前使用 msa_delete 預覽）"])
        selected_examples = sorted(
            large_file_examples.values(),
            key=lambda item: (
                item.get("logical_bytes")
                if isinstance(item.get("logical_bytes"), int)
                and not isinstance(item.get("logical_bytes"), bool)
                else -1,
                str(item.get("path", "")),
            ),
            reverse=True,
        )[:20]
        for item in selected_examples:
            lines.append(
                f"- `{_md(item.get('path'), limit=1000)}`；"
                f"{_human_bytes(item.get('logical_bytes'))} 邏輯大小；"
                f"{_md(item.get('reason'), limit=120)}；"
                "實際釋放量以 msa_delete 預覽為準。"
            )
    text = "\n".join(lines) + "\n"
    if len(text.splitlines()) > PAGE_LIMIT:
        # Retain section headings and counts, while making any omitted rows explicit.
        reduced = lines[:]
        table_start = reduced.index("| 目標 | 狀態 | 下一步 | PR | 成果位置 | 最後活動 |")
        table_end = reduced.index("## 待清理")
        table_rows = reduced[table_start + 2 : table_end]
        reduced[table_start + 2 : table_end] = (
            [
                *table_rows[:10],
                f"| 另有 {max(0, len(table_rows) - 10)} 筆 | 只顯示每條鏈最新一列 | | | | |",
            ]
            if len(table_rows) > 10
            else table_rows
        )
        text = "\n".join(reduced[:PAGE_LIMIT])
        if not text.endswith("\n"):
            text += "\n"
    return text


def _collapsed_count(records: list[JsonObject]) -> int:
    total = 0
    for row in records:
        value = row.get("chain_size")
        if isinstance(value, int) and not isinstance(value, bool):
            total += max(0, value - 1)
    return total


def live_status_snapshot(records: list[JsonObject]) -> JsonObject:
    """Persist complete recent handoff and exceptional live-status rows."""
    handoffs: list[JsonObject] = []
    merged_prs: list[JsonObject] = []
    interrupted: list[JsonObject] = []
    for row in records:
        chain_code = row.get("code")
        for handoff in _object_list(row.get("handed_off")):
            source = handoff.get("from")
            targets = handoff.get("to")
            if isinstance(source, str) and isinstance(targets, list):
                handoffs.append(
                    {
                        "chain_code": chain_code,
                        "from": source,
                        "to": [
                            value for value in cast(list[object], targets) if isinstance(value, str)
                        ],
                    }
                )
        if row.get("live_status") == "PR 已合併但沒結案":
            merged_prs.append({"code": chain_code, "pr": row.get("merged_pr_number")})
        if row.get("interrupted_unclaimed") is True:
            interrupted.append(
                {
                    "code": chain_code,
                    "last_write": row.get("last_write"),
                    "progress_last_line": row.get("progress_last_line"),
                    "handoff_method": row.get("handoff_method"),
                }
            )
    return {
        "handed_off": handoffs,
        "merged_prs": merged_prs,
        "interrupted_unclaimed": interrupted,
    }


def _display_bucket(now: datetime) -> datetime:
    local = now.astimezone(TAIPEI)
    return local.replace(minute=(local.minute // 5) * 5, second=0, microsecond=0)


def _load_state(stream: TextIO) -> JsonObject:
    try:
        stream.seek(0)
        raw = stream.read()
        value: Any = json.loads(raw) if raw else {}
    except (OSError, json.JSONDecodeError, UnicodeError):
        return {}
    return cast(JsonObject, value) if isinstance(value, dict) else {}


def _write_state(stream: TextIO, state: JsonObject) -> None:
    safe = _json_roundtrip(state)
    stream.seek(0)
    stream.truncate()
    stream.write(json.dumps(safe, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    stream.flush()
    os.fsync(stream.fileno())


def _write_page(path: Path, text: str) -> bool:
    old: bytes | None
    try:
        old = path.read_bytes()
    except FileNotFoundError:
        old = None
    changed = old != text.encode("utf-8")
    if not changed:
        return False
    descriptor, temporary = tempfile.mkstemp(prefix=".README-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    return True


def _candidate_priority(task: JsonObject) -> int:
    status = task.get("status")
    next_step = task.get("next_step")
    normalized_step = next_step.casefold() if isinstance(next_step, str) else ""
    if (
        isinstance(status, str)
        and status.upper() in {"BLOCKED", "PARTIAL", "部分完成", "受阻"}
        and "ci" in normalized_step
        and any(word in normalized_step for word in ("等", "wait", "pending", "通過"))
    ):
        return 0
    if _valid_pr_number(task.get("merged_pr_number")) or status == "PR 已合併但沒結案":
        return 1
    if task.get("replacement_pr") is not None or task.get("replacementReferences") is not None:
        return 2
    return 3


def _rotated(values: list[object], *, now: datetime) -> list[object]:
    ordered = sorted(values, key=str)
    if len(ordered) < 2:
        return ordered
    step = min(24, len(ordered))
    while math.gcd(step, len(ordered)) > 1:
        step += 1
    hourly_slot = int(now.astimezone(UTC).timestamp() // 3600)
    offset = (hourly_slot * step) % len(ordered)
    return ordered[offset:] + ordered[:offset]


def _bounded_rotated_sample(
    values: list[JsonObject], *, limit: int, now: datetime
) -> list[JsonObject]:
    if limit < 1:
        return []
    ordered = list(values)
    if len(ordered) <= limit:
        return ordered
    step = max(1, math.ceil(len(ordered) / limit))
    while math.gcd(step, len(ordered)) > 1:
        step += 1
    hourly_slot = int(now.astimezone(UTC).timestamp() // 3600)
    offset = (hourly_slot * limit * step) % len(ordered)
    return [ordered[(offset + index * step) % len(ordered)] for index in range(limit)]


def _interleave_priority_groups(groups: list[list[object]]) -> list[object]:
    """Return one item from each nonempty priority group per round."""
    result: list[object] = []
    for index in range(max((len(group) for group in groups), default=0)):
        result.extend(group[index] for group in groups if index < len(group))
    return result


def _linked_pr_numbers(
    tasks: list[JsonObject],
    *,
    scratch_root: Path,
    now: datetime | None = None,
) -> list[int]:
    effective_now = now or datetime.now(TAIPEI)
    priorities: dict[int, int] = {}
    merged_counts = Counter(
        cast(int, task["merged_pr_number"])
        for task in tasks
        if _valid_pr_number(task.get("merged_pr_number"))
    )
    for task in tasks:
        priority = _candidate_priority(task)
        members = _object_list(task.get("members")) or [task]
        top_number = task.get("pr")
        if _valid_pr_number(top_number):
            top_number_int = cast(int, top_number)
            priorities[top_number_int] = min(priorities.get(top_number_int, 99), priority)
        merged_number = task.get("merged_pr_number")
        if _valid_pr_number(merged_number) and merged_counts[cast(int, merged_number)] == 1:
            merged_number_int = cast(int, merged_number)
            priorities[merged_number_int] = min(priorities.get(merged_number_int, 99), 1)
        chain_code = task.get("code")
        for member in members:
            owner = _as_object(member.get("owner")) or {}
            number = owner.get("pr")
            if _valid_pr_number(number):
                number_int = cast(int, number)
                member_priority = priority if member.get("code") == chain_code else priority + 1
                priorities[number_int] = min(priorities.get(number_int, 99), member_priority)
    groups: list[list[object]] = []
    for priority in sorted(set(priorities.values())):
        group = [number for number, value in priorities.items() if value == priority]
        groups.append(_rotated(cast(list[object], group), now=effective_now))
    return cast(list[int], _interleave_priority_groups(groups))


def _linked_progress_pr_numbers(
    tasks: list[JsonObject],
    *,
    scratch_root: Path,
    now: datetime | None = None,
    evidence: dict[str, int | None] | None = None,
    diagnostics: list[JsonObject] | None = None,
) -> list[int]:
    effective_now = now or datetime.now(TAIPEI)
    candidates: list[tuple[int, bool, JsonObject]] = []
    for task in tasks:
        members = _object_list(task.get("members")) or [task]
        priority = _candidate_priority(task)
        chain_code = task.get("code")
        if _valid_pr_number(task.get("pr")) or _valid_pr_number(task.get("merged_pr_number")):
            continue
        member = next(
            (item for item in members if item.get("code") == chain_code),
            None,
        )
        if member is None:
            continue
        owner = _as_object(member.get("owner")) or {}
        if _valid_pr_number(owner.get("pr")):
            continue
        branch = owner.get("branch") or task.get("branch")
        has_branch = isinstance(branch, str) and bool(branch)
        candidates.append((priority, has_branch, member))

    def prioritized_group(has_branch: bool) -> list[JsonObject]:
        priority_groups: list[list[JsonObject]] = []
        for priority in sorted(
            {value for value, branch_present, _member in candidates if branch_present == has_branch}
        ):
            group = sorted(
                (
                    member
                    for value, branch_present, member in candidates
                    if value == priority and branch_present == has_branch
                ),
                key=lambda member: str(member.get("code", "")),
            )
            priority_groups.append(group)
        ordered: list[JsonObject] = []
        for offset in range(max((len(group) for group in priority_groups), default=0)):
            ordered.extend(group[offset] for group in priority_groups if offset < len(group))
        return ordered

    no_branch = prioritized_group(False)
    with_branch = prioritized_group(True)
    no_branch_sample = _bounded_rotated_sample(
        no_branch, limit=(MAX_PROGRESS_PR_REFERENCE_READS * 4) // 5, now=effective_now
    )
    branch_sample = _bounded_rotated_sample(
        with_branch,
        limit=MAX_PROGRESS_PR_REFERENCE_READS - len(no_branch_sample),
        now=effective_now,
    )
    prioritized = [*no_branch_sample, *branch_sample]
    selected_codes = {
        code for member in prioritized if isinstance((code := member.get("code")), str)
    }
    if diagnostics is not None:
        for _priority, _has_branch, member in candidates:
            code = member.get("code")
            if isinstance(code, str) and code not in selected_codes:
                diagnostics.append(
                    {
                        "code": code,
                        "source": "progress.md",
                        "selection_status": "UNSELECTED",
                        "evidence_status": "NOT_READ",
                        "association_status": "NOT_EVALUATED",
                        "status": "UNSELECTED",
                    }
                )
    numbers: list[int] = []
    seen: set[int] = set()
    for member in prioritized:
        number, unknown = _progress_pr_reference(member, scratch_root=scratch_root)
        code = member.get("code")
        if evidence is not None and isinstance(code, str):
            evidence[code] = number if not unknown else None
        if diagnostics is not None and isinstance(code, str):
            if unknown:
                evidence_status = "READ_UNCERTAIN"
                status = "UNKNOWN"
            elif number is None:
                evidence_status = "NO_REFERENCE"
                status = "NO_EVIDENCE"
            else:
                evidence_status = "UNIQUE_REFERENCE"
                status = "AVAILABLE"
            diagnostics.append(
                {
                    "code": code,
                    "source": "progress.md",
                    "selection_status": "SELECTED",
                    "evidence_status": evidence_status,
                    "association_status": "NOT_EVALUATED",
                    "progress_pr": number,
                    "status": status,
                }
            )
        if not unknown and number is not None and number not in seen:
            seen.add(number)
            numbers.append(number)
    return numbers


def _apply_progress_pr_evidence(
    chains: list[JsonObject],
    evidence: dict[str, int | None],
    prs: list[JsonObject] | None,
    *,
    diagnostics: list[JsonObject],
) -> None:
    current_prs = prs or []
    _by_number, by_branch = pr_lookup(current_prs)
    diagnostic_by_code = {
        cast(str, diagnostic["code"]): diagnostic
        for diagnostic in diagnostics
        if diagnostic.get("source") == "progress.md" and isinstance(diagnostic.get("code"), str)
    }
    number_counts = Counter(
        cast(int, pr["number"]) for pr in current_prs if _valid_pr_number(pr.get("number"))
    )
    branch_counts = Counter(
        cast(str, pr["headRefName"])
        for pr in current_prs
        if isinstance(pr.get("headRefName"), str) and pr.get("headRefName")
    )
    ambiguous_numbers = {number for number, count in number_counts.items() if count > 1}
    ambiguous_branches = {branch for branch, count in branch_counts.items() if count > 1}
    for chain in chains:
        code = chain.get("code")
        if not isinstance(code, str) or code not in evidence:
            continue
        progress_pr = evidence[code]
        diagnostic = diagnostic_by_code.get(code)
        if progress_pr is None:
            if diagnostic is None:
                diagnostic = cast(JsonObject, {"code": code, "source": "progress.md"})
                diagnostics.append(diagnostic)
            if diagnostic.get("status") != "NO_EVIDENCE":
                diagnostic["status"] = "UNKNOWN"
            diagnostic["association_status"] = "UNKNOWN"
            continue
        direct_pr = chain.get("pr")
        branch = chain.get("branch")
        branch_pr: JsonObject | None = (
            cast(JsonObject, by_branch[branch])
            if isinstance(branch, str) and branch in by_branch
            else None
        )
        branch_number = branch_pr.get("number") if branch_pr is not None else None
        conflict = (
            (_valid_pr_number(direct_pr) and direct_pr != progress_pr)
            or (
                _valid_pr_number(chain.get("merged_pr_number"))
                and chain.get("merged_pr_number") != progress_pr
            )
            or (
                isinstance(branch, str)
                and (
                    branch in ambiguous_branches
                    or (branch_pr is not None and branch_number != progress_pr)
                )
            )
            or progress_pr in ambiguous_numbers
        )
        if conflict:
            chain["pr_link_original_pr"] = direct_pr
            chain["pr_link_original_branch"] = branch
            chain["pr"] = None
            chain["branch"] = None
            chain["merged_pr_number"] = None
            chain["pr_link_ambiguous"] = True
            if diagnostic is None:
                diagnostic = cast(JsonObject, {"code": code, "source": "progress.md"})
                diagnostics.append(diagnostic)
            diagnostic["status"] = "AMBIGUOUS"
            diagnostic["association_status"] = "CONFLICT"
            diagnostic["progress_pr"] = progress_pr
            continue
        if not _valid_pr_number(direct_pr) and branch_pr is None:
            chain["pr"] = progress_pr
            chain["pr_link_source"] = "progress.md"
        if diagnostic is None:
            diagnostic = cast(JsonObject, {"code": code, "source": "progress.md"})
            diagnostics.append(diagnostic)
        diagnostic["progress_pr"] = progress_pr
        diagnostic["status"] = "AVAILABLE"
        diagnostic["association_status"] = (
            "CONFIRMED" if number_counts[progress_pr] == 1 else "PR_NOT_IN_CURRENT_SNAPSHOT"
        )


def _linked_pr_branches(tasks: list[JsonObject], *, now: datetime | None = None) -> list[str]:
    effective_now = now or datetime.now(TAIPEI)
    priorities: dict[str, int] = {}
    for task in tasks:
        priority = _candidate_priority(task)
        members = _object_list(task.get("members")) or [task]
        if not _valid_pr_number(task.get("pr")):
            branch = task.get("branch")
            if isinstance(branch, str) and branch:
                priorities[branch] = min(priorities.get(branch, 99), priority)
        for member in members:
            owner = _as_object(member.get("owner")) or {}
            if _valid_pr_number(owner.get("pr")):
                continue
            branch = owner.get("branch")
            if isinstance(branch, str) and branch:
                priorities[branch] = min(priorities.get(branch, 99), priority)
    groups: list[list[object]] = []
    for priority in sorted(set(priorities.values())):
        group = [branch for branch, value in priorities.items() if value == priority]
        groups.append(_rotated(cast(list[object], group), now=effective_now))
    return cast(list[str], _interleave_priority_groups(groups))


def update_page(
    *,
    repo_root: Path,
    scratch_root: Path,
    ledger_dir: Path,
    now: datetime | None = None,
    pr_fetcher: Callable[[Path], tuple[list[JsonObject] | None, str | None]] = fetch_pull_requests,
    free_bytes_reader: Callable[[Path], int] = lambda path: shutil.disk_usage(path).free,
    cleanup_refresh: Callable[[datetime], JsonObject] | None = None,
    auto: bool = False,
    output_root: Path | None = None,
    boot_time_reader: Callable[[], datetime | None] = system_boot_time,
    stale_preview_reader: Callable[[Path], list[JsonObject]] = scan_stale_previews,
) -> tuple[bool, list[str], float]:
    started = time.monotonic()
    effective_now = now or datetime.now(TAIPEI)
    resolved_scratch = scratch_root.resolve()
    if output_root is None:
        if ledger_dir.resolve(strict=False).parent != resolved_scratch:
            raise ValueError("ledger directory must be the direct child _scratch/ledger")
        destination_dir = ledger_dir
    else:
        destination_dir = output_root
        resolved_destination = output_root.resolve(strict=False)
        if resolved_destination == resolved_scratch or not resolved_destination.is_relative_to(
            resolved_scratch
        ):
            raise ValueError("output root must be beneath .task-data/_scratch")
    if destination_dir.is_symlink():
        raise ValueError("ledger output directory must not be a symlink")
    if scratch_root.is_symlink():
        raise ValueError("scratch root must not be a symlink")
    destination_dir.mkdir(parents=True, exist_ok=True)
    ledger_dir = destination_dir
    state_path = destination_dir / "state.json"
    if state_path.is_symlink() or (state_path.exists() and not state_path.is_file()):
        raise ValueError("state.json must be a regular file, not a symlink")
    page_path = ledger_dir / "README.md"
    if page_path.is_symlink():
        raise ValueError("README.md must not be a symlink")
    with state_path.open("a+", encoding="utf-8") as state_stream:
        try:
            fcntl.flock(state_stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False, [], time.monotonic() - started
        previous = _load_state(state_stream)
        cleanup: object = previous.get("cleanup")
        refresh_failed = previous.get("refresh_failed") is True
        cleanup_validation_now = effective_now
        if auto and cleanup_refresh_due(cleanup, effective_now) and cleanup_refresh is not None:
            refresh_started = time.monotonic()
            try:
                refreshed = cleanup_refresh(effective_now)
                cleanup = refreshed
                refresh_failed = False
                refresh_elapsed = max(0.0, time.monotonic() - refresh_started)
                cleanup_validation_now = (
                    datetime.now(TAIPEI)
                    if now is None
                    else effective_now + timedelta(seconds=refresh_elapsed)
                )
            except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
                refresh_failed = True

        (
            scanned,
            task_count,
            legacy_no_done_count,
            legacy_no_owner_count,
            scan_issues,
        ) = scan_run_guard(scratch_root)
        pr_lookup_diagnostics: list[JsonObject] = []
        progress_evidence: dict[str, int | None] = {}
        progress_diagnostics: list[JsonObject] = []
        if pr_fetcher is fetch_pull_requests:
            fresh_prs, _gh_error = fetch_pull_requests(
                repo_root,
                linked_pr_numbers=_linked_pr_numbers(
                    scanned, scratch_root=resolved_scratch, now=effective_now
                ),
                linked_pr_progress_numbers=_linked_progress_pr_numbers(
                    scanned,
                    scratch_root=resolved_scratch,
                    now=effective_now,
                    evidence=progress_evidence,
                    diagnostics=progress_diagnostics,
                ),
                linked_pr_branches=_linked_pr_branches(scanned, now=effective_now),
                cached_prs=(
                    _object_list(cast(list[object], previous["pull_requests"]))
                    if isinstance(previous.get("pull_requests"), list)
                    else []
                ),
                now=effective_now,
                diagnostics=pr_lookup_diagnostics,
            )
        else:
            fresh_prs, _gh_error = pr_fetcher(repo_root)
        if fresh_prs is None:
            old_prs_value = previous.get("pull_requests")
            prs = (
                _object_list(cast(list[object], old_prs_value))
                if isinstance(old_prs_value, list)
                else None
            )
            pr_snapshot_at = previous.get("pr_snapshot_at")
            pr_stale = True
        else:
            prs = fresh_prs
            old_prs = previous.get("pull_requests")
            new_snapshot = _json_roundtrip(fresh_prs)
            old_snapshot = (
                _json_roundtrip(cast(list[object], old_prs)) if isinstance(old_prs, list) else None
            )
            pr_snapshot_at = (
                previous.get("pr_snapshot_at")
                if old_snapshot == new_snapshot and previous.get("pr_snapshot_at")
                else _stamp(effective_now)
            )
            pr_stale = False
        boot_time = boot_time_reader()
        worktree_paths = scan_worktree_paths(repo_root)
        chains = apply_live_statuses(
            scanned,
            now=effective_now,
            boot_time=boot_time,
            scratch_root=scratch_root,
            prs=prs,
            pr_stale=pr_stale,
            progress_evidence=(progress_evidence if pr_fetcher is fetch_pull_requests else None),
            progress_diagnostics=progress_diagnostics,
            worktree_paths=worktree_paths,
        )
        try:
            free_bytes = free_bytes_reader(repo_root)
            if isinstance(free_bytes, bool) or free_bytes < 0:
                free_bytes = None
        except OSError:
            free_bytes = None

        if free_bytes is None:
            alert_state = _as_object(previous.get("alerts")) or {}
            new_alerts = []
        else:
            alert_state, new_alerts = evaluate_space_alerts(
                previous.get("alerts"),
                now=effective_now,
                free_bytes=free_bytes,
            )
        display_bucket = _display_bucket(effective_now).isoformat()
        prior_display = _as_object(previous.get("display_space"))
        prior_display_bytes = prior_display.get("free_bytes") if prior_display is not None else None
        page_free_bytes = (
            prior_display_bytes
            if free_bytes is not None
            and prior_display is not None
            and prior_display.get("bucket") == display_bucket
            and isinstance(prior_display_bytes, int)
            and not isinstance(prior_display_bytes, bool)
            else free_bytes
        )
        stale_previews: list[JsonObject] | None = None
        preview_scan_failed = False
        if free_bytes is not None and free_bytes < 5 * GIB:
            try:
                stale_previews = stale_preview_reader(repo_root)
            except (ImportError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                preview_scan_failed = True
        items, plan_issue, list_statuses, omitted_items, main_lag = _load_plan_inventory(
            cleanup, repo_root, scratch_root, cleanup_validation_now
        )
        visible_cleanup = _visible_cleanup_summary(
            cleanup,
            items,
            statuses=list_statuses,
            omitted=omitted_items,
            main_lag=main_lag,
        )
        resources = build_resources(
            chains,
            items,
            scratch_root=scratch_root,
            trusted=not plan_issue and not refresh_failed,
            worktrees=_worktree_branches(repo_root) if items else {},
        )
        cleanup_preview_issue = plan_issue
        if refresh_failed and not cleanup_preview_issue:
            cleanup_preview_issue = "回收盤點更新失敗"
        previous_digest = _as_object(previous.get("digest")) or {}
        digest = build_digest(
            chains,
            prs,
            resources,
            now=effective_now,
            previous=_as_object(previous_digest.get("state")) or {},
            pr_stale=pr_stale,
        )
        if plan_issue and plan_issue != previous.get("plan_issue"):
            new_alerts.append(plan_issue)
        if pr_stale and previous.get("pr_stale") is not True:
            new_alerts.append("GitHub 狀態未更新")
        changes = [str(item) for item in digest["alerts"]]
        new_alerts.extend(_clean_text(item, limit=140) for item in changes[:5])
        if len(changes) > 5:
            new_alerts.append(f"其餘 {len(changes) - 5} 項請看總表")
        page = render_page(
            now=effective_now,
            free_bytes=page_free_bytes,
            records=chains,
            task_count=task_count,
            legacy_no_done_count=legacy_no_done_count,
            legacy_no_owner_count=legacy_no_owner_count,
            scan_issues=scan_issues,
            prs=prs,
            pr_snapshot_at=pr_snapshot_at,
            pr_stale=pr_stale,
            cleanup=visible_cleanup,
            repo_root=repo_root,
            ledger_dir=ledger_dir,
            current_free_bytes=free_bytes,
            resources=resources,
            plan_issue=cleanup_preview_issue,
            weekly=digest.get("handoff_7d"),
            stale_previews=stale_previews,
            preview_scan_failed=preview_scan_failed,
            cleanup_refresh_failed=refresh_failed,
        )
        changed = _write_page(page_path, page)
        next_state: JsonObject = {
            "version": 2,
            "digest": digest,
            "live_status": live_status_snapshot(chains),
            "plan_issue": plan_issue,
            "refresh_failed": refresh_failed,
            "pr_stale": pr_stale,
            "scan_issues": scan_issues,
            "task_count": task_count,
            "chain_count": len(chains),
            "collapsed_rows": _collapsed_count(chains),
            "scan_issue_count": len(scan_issues),
            "pull_requests": prs if prs is not None else previous.get("pull_requests", []),
            "pr_lookup_diagnostics": (
                {
                    "fetch": pr_lookup_diagnostics[0] if pr_lookup_diagnostics else None,
                    "progress_links": progress_diagnostics,
                }
                if pr_fetcher is fetch_pull_requests
                else previous.get("pr_lookup_diagnostics")
            ),
            "pr_snapshot_at": pr_snapshot_at,
            "cleanup": cleanup,
            "alerts": alert_state,
            "display_space": {"bucket": display_bucket, "free_bytes": page_free_bytes},
        }
        _write_state(state_stream, next_state)
        fcntl.flock(state_stream.fileno(), fcntl.LOCK_UN)
    return changed, new_alerts, time.monotonic() - started


def _run_reclaim_refresh(
    *, repo_root: Path, artifact_root: Path, python: Path, now: datetime
) -> JsonObject:
    scratch_root = repo_root / ".task-data" / "_scratch"
    if artifact_root.is_symlink() or not artifact_root.resolve(strict=False).is_relative_to(
        scratch_root.resolve()
    ):
        raise ValueError("artifact root must be beneath .task-data/_scratch and not a symlink")
    artifact_root.mkdir(parents=True, exist_ok=True)
    base_name = "reclaim-" + now.astimezone(TAIPEI).strftime("%Y%m%d-%H%M%S")
    output_dir = artifact_root / base_name
    suffix = 1
    while output_dir.exists():
        output_dir = artifact_root / f"{base_name}-{suffix}"
        suffix += 1
    result = subprocess.run(
        [
            str(python),
            str(repo_root / "tools" / "msa_reclaim_plan.py"),
            "--output-dir",
            str(output_dir),
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=60 * 60,
    )
    plan_path = output_dir / "plan.json"
    plan, error = _read_object(plan_path)
    if plan is None:
        raise RuntimeError(
            f"reclaim inventory failed (exit={result.returncode}): "
            f"{error or result.stderr.strip() or result.stdout.strip()}"
        )
    if result.returncode != 0 and plan.get("status") == "COMPLETE":
        raise RuntimeError("reclaim exit status disagrees with plan")
    return summarize_reclaim_plan(
        plan, observed_at=_parse_time(plan.get("observed_at")) or now, plan_path=output_dir
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--light", action="store_true", help="refresh the single ledger page")
    modes.add_argument(
        "--auto", action="store_true", help="refresh stale reclaim data, then the page"
    )
    parser.add_argument(
        "--artifact-root", type=Path, help="scratch destination for full reclaim plan outputs"
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        help="project root override for read-only verification from a separate worktree",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        help="write the page and state beneath this scratch directory instead of the formal ledger",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    repo_root = (
        args.repo_root.resolve()
        if args.repo_root is not None
        else Path(__file__).resolve().parents[1]
    )
    scratch_root = repo_root / ".task-data" / "_scratch"
    ledger_dir = scratch_root / "ledger"
    cleanup_refresh: Callable[[datetime], JsonObject] | None = None
    if args.auto:
        artifact_root = args.artifact_root
        if artifact_root is None:
            print("CHANGED=0\nALERT=none")
            print("ERROR=--auto requires --artifact-root for reclaim-plan output", file=sys.stderr)
            return 2
        python = repo_root / ".venv" / "bin" / "python"

        def refresh_reclaim(now: datetime) -> JsonObject:
            return _run_reclaim_refresh(
                repo_root=repo_root,
                artifact_root=artifact_root,
                python=python,
                now=now,
            )

        cleanup_refresh = refresh_reclaim

    try:
        changed, alerts, elapsed = update_page(
            repo_root=repo_root,
            scratch_root=scratch_root,
            ledger_dir=ledger_dir,
            output_root=args.output_root,
            cleanup_refresh=cleanup_refresh,
            auto=args.auto,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print("CHANGED=0\nALERT=none")
        print(f"ERROR={exc}", file=sys.stderr)
        return 2
    print(f"CHANGED={1 if changed else 0}")
    print("ALERT=" + ("; ".join(alerts) if alerts else "none"))
    print(f"msa_ledger_page: {elapsed:.3f}s", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
