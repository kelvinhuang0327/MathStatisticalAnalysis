#!/usr/bin/env python3
"""Render the single-file MSA handover and cleanup ledger."""
# ruff: noqa: RUF001 -- the user-facing page is written in Traditional Chinese.

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO, cast
from urllib.parse import quote
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")
RUN_GUARD = re.compile(r"^run-guard-(\d{8})$")
INDEX_PREFIXES = ("branch-", "goal-", "output-root-", "continued-", "pr-")
GIB = 1024**3
LARGE_FILE_BYTES = 100 * 1024**2
FULL_SCAN_AGE = timedelta(hours=20)
STALE_SCAN_AGE = timedelta(hours=36)
ALERT_RESET_BYTES = 12 * GIB
PAGE_LIMIT = 150
CLEAR_CATEGORIES = frozenset(
    {"DELETE_NOW", "BACKUP_DELETE_NOW", "CLONE_DELETE_NOW", "SCRATCH_DELETE_NOW"}
)
SAVE_CATEGORIES = frozenset({"SALVAGE_NOW", "UNPUSHED", "DIRTY_NOT_SALVAGEABLE"})
PR_FIELDS = (
    "number,title,url,state,isDraft,mergeable,reviewDecision,statusCheckRollup,"
    "headRefName,baseRefName,updatedAt,mergedAt,closedAt"
)
PR_SUMMARY_FIELDS = (
    "number,title,url,state,isDraft,mergeable,reviewDecision,"
    "headRefName,baseRefName,updatedAt,mergedAt,closedAt"
)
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


def scan_run_guard(scratch_root: Path) -> tuple[list[JsonObject], int, int, list[str]]:
    """Read task codes once, including claims stored below helper indexes."""
    tasks: dict[str, JsonObject] = {}
    issues: list[str] = []
    if scratch_root.is_symlink() or not scratch_root.is_dir():
        return [], 0, 0, ["scratch root is missing or unsafe"]

    roots: list[tuple[Path, datetime]] = []
    try:
        candidates = list(scratch_root.iterdir())
    except OSError as exc:
        return [], 0, 0, [f"scratch root cannot be listed: {exc}"]
    for candidate in candidates:
        match = RUN_GUARD.fullmatch(candidate.name)
        if match is None or candidate.is_symlink() or not candidate.is_dir():
            continue
        try:
            day = datetime.strptime(match.group(1), "%Y%m%d").replace(tzinfo=TAIPEI)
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
                    claim
                    for claim in claims
                    if not claim.is_symlink() and claim.is_dir()
                )
                continue
            primary_paths.append(child)

        # Canonical records win over index copies; aliases still fill fields missing
        # from the canonical directory but must not create extra task codes.
        task_records = [(path, False) for path in sorted(primary_paths)] + [
            (path, True) for path in sorted(alias_paths)
        ]
        for child, is_alias in task_records:
            owner, owner_error = _read_object(child / "owner.json")
            code_value = owner.get("code") if owner is not None else None
            code = code_value if isinstance(code_value, str) and code_value else child.name
            if owner_error is not None:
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
                "owner": owner,
                "done": done,
                "released": (child / "RELEASED").is_file(),
                "root_day": _stamp(root_day),
                "legacy_before_done_format": root_day.date().isoformat() < "2026-12-21",
            }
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

    records = list(tasks.values())
    chains = build_chains(records)
    legacy_count = sum(
        1
        for task in records
        if task.get("legacy_before_done_format") is True and task.get("done") is None
    )
    return chains, len(tasks), legacy_count, issues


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


def _status(task: JsonObject) -> str:
    done = _as_object(task.get("done"))
    if done is not None:
        outcome = done.get("outcome")
        return _clean_text(outcome, limit=32) if isinstance(outcome, str) else "已結案"
    if task.get("released") is True:
        return "已釋放"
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
            if (
                raw_item.get("classification") != "CLEAR_CANDIDATE"
                or isinstance(raw_item.get("keep_reason"), str)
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
    checks = _object_list(raw_check_items)
    if len(checks) != len(raw_check_items):
        return False
    return all(
        check.get("status") == "COMPLETED" and check.get("conclusion") == "SUCCESS"
        for check in checks
    )


def _normalize_pr(value: object) -> JsonObject | None:
    if not isinstance(value, dict):
        return None
    row = cast(JsonObject, value)
    number = row.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        return None
    return {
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
            "baseRefName",
            "updatedAt",
            "mergedAt",
            "closedAt",
        )
    }


def fetch_pull_requests(repo_root: Path) -> tuple[list[JsonObject] | None, str | None]:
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

    all_prs, error = query("all", PR_SUMMARY_FIELDS)
    if all_prs is None:
        return None, error
    open_prs, error = query("open", PR_FIELDS)
    if open_prs is None:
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
                "groups": summaries,
            }
        ),
    )


def cleanup_refresh_due(cleanup: object, now: datetime) -> bool:
    cleanup_obj = _as_object(cleanup)
    if cleanup_obj is None:
        return True
    observed = _parse_time(cleanup_obj.get("observed_at"))
    return observed is None or now.astimezone(UTC) - observed > FULL_SCAN_AGE


def cleanup_is_expired(cleanup: object, now: datetime) -> bool:
    cleanup_obj = _as_object(cleanup)
    observed = _parse_time(cleanup_obj.get("observed_at")) if cleanup_obj is not None else None
    return observed is None or now.astimezone(UTC) - observed > STALE_SCAN_AGE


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


def _pr_lookup(prs: list[JsonObject]) -> tuple[dict[int, JsonObject], dict[str, JsonObject]]:
    by_number: dict[int, JsonObject] = {}
    by_branch: dict[str, JsonObject] = {}
    for pr in prs:
        number = pr.get("number")
        if isinstance(number, int) and not isinstance(number, bool):
            by_number[number] = pr
        branch = pr.get("headRefName")
        if isinstance(branch, str) and branch:
            by_branch[branch] = pr
    return by_number, by_branch


def _pr_text(
    task: JsonObject, by_number: dict[int, JsonObject], by_branch: dict[str, JsonObject]
) -> str:
    number = task.get("pr")
    pr: JsonObject | None = (
        by_number.get(number) if isinstance(number, int) and not isinstance(number, bool) else None
    )
    branch = task.get("branch")
    if pr is None and isinstance(branch, str):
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
    prs: list[JsonObject] | None,
    pr_snapshot_at: object,
    pr_stale: bool,
    cleanup: object,
    repo_root: Path,
    ledger_dir: Path,
) -> str:
    current_minute = _display_bucket(now)
    cleanup_obj = _as_object(cleanup)
    cleanup_groups = _as_object(cleanup_obj.get("groups")) if cleanup_obj is not None else None
    cleanup_at = cleanup_obj.get("observed_at") if cleanup_obj is not None else None
    cleanup_time = _parse_time(cleanup_at)
    cleanup_text = _display_stamp(cleanup_at) if cleanup_time is not None else "查不到"
    if cleanup_is_expired(cleanup, now):
        cleanup_text += "（過期，超過 36 小時）"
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
            "更新時間超過 2 小時代表排程停了。"
        ),
        (
            f"資料來源：run-guard={'部分讀取' if scan_issues else '已讀'}（{task_count} 個代號）；"
            f"GitHub PR={pr_source}；回收盤點={cleanup_text}。"
        ),
        "",
        "## 待你處理",
    ]

    merged_prs = prs or []
    ready_prs = sorted(
        (pr for pr in merged_prs if is_mergeable_pr(pr)),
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
    else:
        lines.append("- 可合併 PR：0 筆；需 PR 可合併且所有已列檢查成功。")

    clear_group = _as_object(cleanup_groups.get("clear")) if cleanup_groups is not None else None
    plan_clear_list = _object_list(clear_group.get("items")) if clear_group is not None else []
    large_file_items: dict[str, JsonObject] = {}
    for row in records:
        for item in _object_list(row.get("large_file_items")):
            path = item.get("path")
            if isinstance(path, str):
                large_file_items[path] = item
    large_clear_list = list(large_file_items.values())
    clear_list = [*large_clear_list, *plan_clear_list]
    plan_clear_count = clear_group.get("count") if clear_group is not None else None
    clear_count = (
        plan_clear_count + len(large_clear_list)
        if isinstance(plan_clear_count, int) and not isinstance(plan_clear_count, bool)
        else len(large_clear_list)
        if large_clear_list
        else plan_clear_count
    )
    clear_extra = max(0, clear_count - len(clear_list)) if isinstance(clear_count, int) else 0
    lines.append("**可清理清單**（[msa_delete 預覽工具](../../../tools/msa_delete.py)）")
    if isinstance(clear_count, int) and clear_count == 0:
        lines.append("- 0 筆。")
    elif isinstance(clear_count, int):
        for item in clear_list[:5]:
            path = _md(item.get("path"), limit=130)
            reason = _md(item.get("reason"), limit=100)
            lines.append(
                f"- `{path}`；{_human_bytes(item.get('logical_bytes'))} 邏輯大小；"
                f"{reason}；預覽：`{_command_for_item(item, repo_root)}`"
            )
        if clear_extra:
            lines.append(f"- 另有 {clear_extra} 筆，詳見待清理摘要與完整盤點指令。")
    else:
        lines.append("- 查不到；不判定可清。")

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
        pr_numbers, pr_branches = _pr_lookup(merged_prs)
        for row in records[:30]:
            target = _md(row.get("target") or row.get("code"), limit=72)
            status = _md(row.get("status"), limit=32)
            next_step = _md(row.get("next_step"), limit=84)
            pr_text = _pr_text(row, pr_numbers, pr_branches)
            result = _result_display(row.get("result"), repo_root=repo_root, ledger_dir=ledger_dir)
            last = _display_stamp(row.get("last_activity"))
            lines.append(f"| {target} | {status} | {next_step} | {pr_text} | {result} | {last} |")
        if len(records) > 30:
            lines.append(f"| 另有 {len(records) - 30} 筆 | 只顯示每條鏈最新一列 | | | | |")

    lines.extend(["", "## 待清理", "盤點資料僅供 Owner 審核；頁面不執行刪除。"])
    lines.append(f"盤點時間：{cleanup_text}。")
    if cleanup_groups is not None:
        for key, title in (("clear", "可清"), ("save_first", "要先保存"), ("retain", "保留")):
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
    if isinstance(plan_path, str):
        commands = Path(plan_path) / "owner_commands.md"
        try:
            link = os.path.relpath(commands, ledger_dir)
        except ValueError:
            link = str(commands)
        lines.append(f"完整盤點與 Owner 指令：[owner_commands.md]({link})。")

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
            f"交接鏈 {len(records)} 條；合併列 {_collapsed_count(records)} 條。",
            (
                f"2026-12-21 前未有 DONE 的歷史紀錄：{legacy_no_done_count} 筆（只列總數；"
                "本次以現存 run-guard 代號去重，與 15:20 查證的 718 筆相差 "
                f"{abs(718 - legacy_no_done_count)} 筆，採本次讀取結果）。"
            ),
        ]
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
) -> tuple[bool, list[str], float]:
    started = time.monotonic()
    effective_now = now or datetime.now(TAIPEI)
    resolved_scratch = scratch_root.resolve()
    if ledger_dir.resolve(strict=False).parent != resolved_scratch:
        raise ValueError("ledger directory must be the direct child _scratch/ledger")
    if ledger_dir.is_symlink():
        raise ValueError("ledger directory must not be a symlink")
    if scratch_root.is_symlink():
        raise ValueError("scratch root must not be a symlink")
    ledger_dir.mkdir(parents=True, exist_ok=True)
    state_path = ledger_dir / "state.json"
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
        if auto and cleanup_refresh_due(cleanup, effective_now) and cleanup_refresh is not None:
            try:
                refreshed = cleanup_refresh(effective_now)
                cleanup = refreshed
            except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
                pass

        scanned, task_count, legacy_no_done_count, scan_issues = scan_run_guard(scratch_root)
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
        chains = scanned
        page = render_page(
            now=effective_now,
            free_bytes=page_free_bytes,
            records=chains,
            task_count=task_count,
            legacy_no_done_count=legacy_no_done_count,
            scan_issues=scan_issues,
            prs=prs,
            pr_snapshot_at=pr_snapshot_at,
            pr_stale=pr_stale,
            cleanup=cleanup,
            repo_root=repo_root,
            ledger_dir=ledger_dir,
        )
        changed = _write_page(page_path, page)
        next_state: JsonObject = {
            "version": 1,
            "task_count": task_count,
            "chain_count": len(chains),
            "collapsed_rows": _collapsed_count(chains),
            "scan_issue_count": len(scan_issues),
            "pull_requests": prs if prs is not None else previous.get("pull_requests", []),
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
    return summarize_reclaim_plan(plan, observed_at=now, plan_path=output_dir)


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
