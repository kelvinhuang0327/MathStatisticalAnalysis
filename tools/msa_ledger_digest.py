"""Build a compact, deduplicated summary for the MSA handover ledger."""

# ruff: noqa: RUF001 -- Traditional Chinese alert strings are user-facing.

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast


def _time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def _text(value: object, fallback: str = "") -> str:
    return value.strip()[:180] if isinstance(value, str) else fallback


def _full_text(value: object, fallback: str = "") -> str:
    return value.strip() if isinstance(value, str) else fallback


def _ci_state(pr: dict[str, Any] | None, *, stale: bool) -> str:
    if stale or pr is None:
        return "UNKNOWN"
    checks = pr.get("statusCheckRollup")
    if not isinstance(checks, list) or not checks:
        return "UNKNOWN"
    typed_checks: list[dict[str, Any]] = []
    for check in cast(list[object], checks):
        if not isinstance(check, dict):
            return "UNKNOWN"
        typed_checks.append(cast(dict[str, Any], check))
    if any(check.get("status") != "COMPLETED" for check in typed_checks):
        return "PENDING"
    if any(check.get("conclusion") in ("FAILURE", "TIMED_OUT") for check in typed_checks):
        return "FAIL"
    return (
        "PASS" if all(check.get("conclusion") == "SUCCESS" for check in typed_checks) else "UNKNOWN"
    )


def _closure_status(task_status: str) -> str:
    """Keep the Guard task outcome separate from its GitHub delivery state."""
    if task_status == "COMPLETED":
        return "COMPLETED"
    if task_status == "PARTIAL":
        return "PARTIAL"
    if task_status == "BLOCKED":
        return "BLOCKED"
    if task_status == "FAILED":
        return "FAILED"
    if task_status in {"IN_PROGRESS", "進行中"}:
        return "OPEN"
    if task_status in {"CLOSED", "RELEASED", "HISTORICAL_UNCONFIRMED", "UNAVAILABLE"}:
        return task_status
    return "UNKNOWN"


def _delivery_status(pr: dict[str, Any] | None, *, stale: bool, linked: bool) -> str:
    if stale:
        return "UNKNOWN"
    if pr is None:
        return "UNKNOWN" if linked else "NOT_LINKED"
    state = pr.get("state")
    if state == "MERGED":
        return "MERGED"
    if state == "OPEN":
        return "OPEN"
    if state == "CLOSED":
        return "CLOSED_UNMERGED"
    return "UNKNOWN"


def pr_lookup(
    prs: list[dict[str, Any]],
) -> tuple[dict[int, dict[str, Any]], dict[str, dict[str, Any]]]:
    numbers: dict[int, dict[str, Any]] = {}
    branches: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    for pr in prs:
        number = pr.get("number")
        if isinstance(number, int) and not isinstance(number, bool):
            numbers[number] = pr
        branch = pr.get("headRefName")
        if isinstance(branch, str) and branch:
            if branch in seen:
                branches.pop(branch, None)
            else:
                branches[branch] = pr
                seen.add(branch)
    return numbers, branches


def build_digest(
    chains: list[dict[str, Any]],
    prs: list[dict[str, Any]] | None,
    resources: list[dict[str, Any]],
    *,
    now: datetime,
    previous: dict[str, Any],
    pr_stale: bool,
) -> dict[str, Any]:
    """Summarize known task states without inferring formal or UI acceptance."""
    current = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    by_number, by_branch = pr_lookup(prs or [])
    rows: list[dict[str, Any]] = []
    alert_map: dict[str, str] = {}
    recent: list[dict[str, Any]] = []

    for chain in chains:
        code = _text(chain.get("code"), "UNKNOWN")
        status = _text(chain.get("status"), "UNKNOWN").upper()
        branch = _text(chain.get("branch"))
        pr_number = chain.get("pr")
        pr = by_number.get(pr_number) if isinstance(pr_number, int) else None
        if pr_number is None and branch:
            pr = by_branch.get(branch)
        if pr_stale:
            pr = None
        last_activity = _time(chain.get("last_activity"))
        result = _full_text(chain.get("result"))
        linked = isinstance(pr_number, int) or bool(branch)
        task_status = status
        row = {
            "code": code,
            "target": _text(chain.get("target")),
            "status": task_status,
            "task_status": task_status,
            "closure_status": _closure_status(task_status),
            "next_by": _text(chain.get("next_by")),
            "next_step": _text(chain.get("next_step"), "UNKNOWN"),
            "last_activity": chain.get("last_activity") if last_activity else None,
            "handoff_count": chain.get("collapsed_rows", 0),
            "pr": pr_number if isinstance(pr_number, int) else (pr or {}).get("number"),
            "original_pr": pr_number if isinstance(pr_number, int) else (pr or {}).get("number"),
            "effective_pr": (
                pr_number
                if pr is not None and isinstance(pr_number, int)
                else (pr or {}).get("number")
            ),
            "replacement_pr": None,
            "replacement_status": (
                "UNKNOWN"
                if pr_stale or (pr is not None and pr.get("state") == "CLOSED")
                else "NOT_INDICATED"
            ),
            "pr_state": (pr or {}).get("state") or "UNKNOWN",
            "delivery_status": _delivery_status(pr, stale=pr_stale, linked=linked),
            "branch": branch or None,
            "local_evidence": "RECORDED" if result else "UNKNOWN",
            "result": result or None,
            "pr_ci": _ci_state(pr, stale=pr_stale),
            "formal_data": "UNKNOWN",
            "ui_readback": "UNKNOWN",
        }
        rows.append(row)
        if last_activity is not None and current - timedelta(days=7) <= last_activity <= current:
            recent.append(row)

        if status in {"BLOCKED", "FAILED", "PARTIAL"} or row["next_by"] == "owner":
            key = f"task:{code}:{status}:{row['next_step']}"
            alert_map[key] = f"{code}：{status}；下一步：{row['next_step']}"
        if pr is not None and not pr_stale:
            ci = row["pr_ci"]
            if ci == "FAIL":
                key = f"pr:{pr.get('number')}:ci-failed"
                alert_map[key] = f"PR #{pr.get('number')}：CI 失敗，需檢視"
            elif pr.get("state") == "OPEN" and pr.get("reviewDecision") in {
                "CHANGES_REQUESTED",
                "REVIEW_REQUIRED",
            }:
                key = f"pr:{pr.get('number')}:review:{pr.get('reviewDecision')}"
                alert_map[key] = f"PR #{pr.get('number')}：{pr.get('reviewDecision')}"

    valid_resource_statuses = {"PREVIEW_ONLY", "HOLD", "SAVE_FIRST", "CODE_REVIEW"}
    resource_rows: list[dict[str, Any]] = []
    for resource in resources:
        status_value = resource.get("status")
        status = (
            status_value
            if isinstance(status_value, str) and status_value in valid_resource_statuses
            else "HOLD"
        )
        item = {
            "code": _text(resource.get("code"), "UNKNOWN"),
            "path": _full_text(resource.get("path"), "UNKNOWN"),
            "status": status,
            "reason": _text(resource.get("reason"), "原因未知"),
            "category": _text(resource.get("category"), "UNKNOWN"),
            "logical_bytes": resource.get("logical_bytes")
            if isinstance(resource.get("logical_bytes"), int)
            and not isinstance(resource.get("logical_bytes"), bool)
            else None,
            "private_bytes": resource.get("private_bytes")
            if isinstance(resource.get("private_bytes"), int)
            and not isinstance(resource.get("private_bytes"), bool)
            else None,
        }
        resource_rows.append(item)
        if status in {"SAVE_FIRST", "CODE_REVIEW", "PREVIEW_ONLY"}:
            key = f"resource:{item['code']}:{item['path']}:{status}:{item['reason']}"
            alert_map[key] = f"{item['code']}：資源 {status}；{item['reason']} · {item['path']}"

    prior_keys = previous.get("active_alert_keys")
    was_initialized = previous.get("initialized") is True
    prior: set[str] = set()
    if isinstance(prior_keys, list):
        prior = {value for value in cast(list[object], prior_keys) if isinstance(value, str)}
    new_alerts = [
        alert_map[key] for key in sorted(alert_map) if was_initialized and key not in prior
    ]
    active_keys = set(alert_map)
    if pr_stale:
        active_keys.update(key for key in prior if key.startswith("pr:"))
    outcomes = [row["status"] for row in recent]
    closed_statuses = {"COMPLETED", "PARTIAL", "FAILED", "BLOCKED"}
    status_groups = {
        "COMPLETED": {"COMPLETED"},
        "PARTIAL": {"PARTIAL"},
        "BLOCKED": {"BLOCKED"},
        "FAILED": {"FAILED"},
        "IN_PROGRESS": {"IN_PROGRESS", "進行中"},
        "HISTORICAL_UNCONFIRMED": {"歷史未確認"},
        "CLOSED": {"已結案"},
        "RELEASED": {"已釋放"},
        "UNAVAILABLE": {"查不到"},
    }
    status_counts = {
        label: sum(value in members for value in outcomes)
        for label, members in status_groups.items()
    }
    status_counts["OTHER_OR_UNKNOWN"] = len(outcomes) - sum(status_counts.values())
    blocker_ownership = {
        state: {
            owner: sum(row["status"] == state and row["next_by"] == owner for row in recent)
            for owner in ("owner", "agent")
        }
        for state in ("BLOCKED", "FAILED")
    }
    for state in blocker_ownership:
        blocker_ownership[state]["unassigned"] = status_counts[state] - sum(
            blocker_ownership[state].values()
        )
    missing_next_step = sum(
        row["status"] in {"BLOCKED", "FAILED"} and row["next_step"] in {"", "UNKNOWN", "未填下一步"}
        for row in recent
    )
    summary = {
        "window_days": 7,
        "chains": len(recent),
        "closed": sum(value in closed_statuses for value in outcomes),
        "completed": sum(value == "COMPLETED" for value in outcomes),
        "blocked": sum(value in {"BLOCKED", "FAILED"} for value in outcomes),
        "active": sum(value in {"IN_PROGRESS", "進行中"} for value in outcomes),
        "status_counts": status_counts,
        "completion_rate": {
            "numerator": status_counts["COMPLETED"],
            "denominator": len(recent),
            "rate": status_counts["COMPLETED"] / len(recent) if recent else None,
        },
        "blocker_ownership": blocker_ownership,
        "blockers_missing_next_step": missing_next_step,
        "collapsed_handoffs": sum(
            row["handoff_count"]
            for row in recent
            if isinstance(row["handoff_count"], int) and not isinstance(row["handoff_count"], bool)
        ),
        "resource_counts": {
            status: sum(resource["status"] == status for resource in resource_rows)
            for status in sorted(valid_resource_statuses)
        },
    }
    return {
        "generated_at": current.isoformat(),
        "pr_snapshot": "STALE" if pr_stale or prs is None else "CURRENT",
        "alerts": new_alerts,
        "state": {"initialized": True, "active_alert_keys": sorted(active_keys)},
        "handoff_7d": summary,
        "tasks": rows,
        "resources": resource_rows,
        "acceptance_layers": ["local_evidence", "pr_ci", "formal_data", "ui_readback"],
    }
