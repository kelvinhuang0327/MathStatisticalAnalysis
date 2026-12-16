#!/usr/bin/env python3
"""Read-only MSA v2 process metrics, grouped by original run-guard demand."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

RUN_GUARD_PATTERN = re.compile(r"^run-guard-(\d{8})$")
HELPER_PREFIXES = ("goal-", "branch-", "pr-")
INTERACTIVE_AUTHORIZATION = "interactive terminal confirmation"
TAIPEI = ZoneInfo("Asia/Taipei")
DECISION_REVIEW_STATES = {"APPROVED", "CHANGES_REQUESTED"}
JsonObject = dict[str, Any]


class _Arguments(argparse.Namespace):
    scratch_root: Path
    repo: Path
    changelog: Path | None
    pr_history_json: Path | None
    owner_login: str | None
    since: str | None
    until: str | None
    format: str


@dataclass(frozen=True)
class _RunRecord:
    code: str
    day: date
    days: frozenset[date]
    owner: JsonObject | None
    released: bool
    issue: str | None = None


@dataclass(frozen=True)
class _PullRequest:
    number: int
    head_branch: str | None
    merged: bool | None
    closed: bool | None
    reviews: tuple[JsonObject, ...] | None


def _parse_day(value: str | None, option: str) -> date | None:
    if value is None:
        return None
    if re.fullmatch(r"\d{8}", value) is None:
        raise ValueError(f"{option} must use YYYYMMDD")
    try:
        parsed = datetime.strptime(value, "%Y%m%d").date()
    except ValueError as exc:
        raise ValueError(f"{option} must be a valid date in YYYYMMDD form") from exc
    if parsed.strftime("%Y%m%d") != value:
        raise ValueError(f"{option} must be a valid date in YYYYMMDD form")
    return parsed


def _parse_created_at(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def _read_owner(path: Path, code: str) -> tuple[dict[str, object] | None, str | None]:
    owner_path = path / "owner.json"
    if owner_path.is_symlink() or not owner_path.is_file():
        return None, "owner.json missing or is a symlink"
    try:
        loaded: Any = json.loads(owner_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, "owner.json unreadable or invalid JSON"
    if not isinstance(loaded, dict):
        return None, "owner.json is not an object"
    owner = cast(JsonObject, loaded)
    if owner.get("code") != code or _parse_created_at(owner.get("created_at")) is None:
        return None, "owner.json is missing valid code or created_at"
    return owner, None


def _collect_record_paths(
    scratch_root: Path,
) -> tuple[dict[str, list[tuple[Path, date, bool]]], int, list[str]]:
    grouped: dict[str, list[tuple[Path, date, bool]]] = defaultdict(list)
    roots_scanned = 0
    issues: list[str] = []
    if scratch_root.is_symlink() or not scratch_root.exists():
        return grouped, roots_scanned, ["scratch root is missing or a symlink"]

    roots: list[tuple[Path, date]] = []
    candidates = [scratch_root] if RUN_GUARD_PATTERN.fullmatch(scratch_root.name) else []
    try:
        candidates.extend(scratch_root.iterdir())
    except OSError:
        return grouped, roots_scanned, ["scratch root could not be listed"]

    for candidate in candidates:
        match = RUN_GUARD_PATTERN.fullmatch(candidate.name)
        if match is None:
            continue
        if candidate.is_symlink() or not candidate.is_dir():
            issues.append("a run-guard root is not a readable directory")
            continue
        try:
            root_day = datetime.strptime(match.group(1), "%Y%m%d").date()
        except ValueError:
            issues.append("a run-guard root has an invalid date")
            continue
        roots.append((candidate, root_day))

    for root, root_day in sorted(roots, key=lambda item: item[1]):
        roots_scanned += 1
        try:
            children = list(root.iterdir())
        except OSError:
            issues.append("a run-guard root could not be listed")
            continue
        for child in children:
            if child.is_symlink() or not child.is_dir():
                continue
            if child.name == "claims":
                continue
            if child.name.startswith(HELPER_PREFIXES):
                claims = child / "claims"
                if claims.is_symlink():
                    issues.append("a helper claims directory is a symlink")
                    continue
                if not claims.is_dir():
                    continue
                try:
                    claim_paths = list(claims.iterdir())
                except OSError:
                    issues.append("a helper claims directory could not be listed")
                    continue
                for claim in claim_paths:
                    if claim.is_symlink() or not claim.is_dir():
                        continue
                    grouped[claim.name].append((claim, root_day, (claim / "RELEASED").exists()))
                continue
            grouped[child.name].append((child, root_day, (child / "RELEASED").exists()))
    return grouped, roots_scanned, issues


def _build_records(
    grouped: dict[str, list[tuple[Path, date, bool]]],
) -> tuple[dict[str, _RunRecord], int]:
    records: dict[str, _RunRecord] = {}
    conflicts = 0
    for code, entries in grouped.items():
        owners: list[JsonObject] = []
        issues: list[str] = []
        days: set[date] = set()
        released = False
        for path, root_day, is_released in entries:
            days.add(root_day)
            released = released or is_released
            owner, issue = _read_owner(path, code)
            if owner is None:
                issues.append(issue or "owner metadata is unknown")
            else:
                owners.append(owner)
        owner: JsonObject | None = None
        if not issues and owners and all(candidate == owners[0] for candidate in owners):
            owner = owners[0]
        elif not issues and owners:
            conflicts += 1
        distinct_days = frozenset(days)
        issue = issues[0] if issues else "conflicting owner records" if owner is None else None
        records[code] = _RunRecord(
            code=code,
            day=min(days),
            days=distinct_days,
            owner=owner,
            released=released,
            issue=issue,
        )
    return records, conflicts


def _continuation(record: _RunRecord) -> tuple[str, str | None]:
    owner = record.owner
    if owner is None or "continued_from" not in owner:
        return "unknown", None
    value = owner["continued_from"]
    if value is None:
        return "root", None
    if isinstance(value, str) and value.strip():
        return "child", value
    return "unknown", None


def _resolve_root(
    code: str,
    records: dict[str, _RunRecord],
    memo: dict[str, str | None],
    active: set[str],
) -> str | None:
    if code in memo:
        return memo[code]
    if code in active:
        memo[code] = None
        return None
    record = records.get(code)
    if record is None:
        memo[code] = None
        return None
    state, parent = _continuation(record)
    if state == "root":
        memo[code] = code
        return code
    if state != "child" or parent is None:
        memo[code] = None
        return None
    active.add(code)
    result = _resolve_root(parent, records, memo, active)
    active.remove(code)
    memo[code] = result
    return result


def _association(record: _RunRecord) -> tuple[str, str | None]:
    owner = record.owner
    if owner is None:
        return "unknown", None
    branch_value = owner.get("branch")
    pr_value = owner.get("pr")
    branch: str | None = None
    if isinstance(branch_value, str) and branch_value.strip():
        branch = branch_value.strip()
    branch_is_known = (
        "branch" in owner
        and (branch_value is None or (isinstance(branch_value, str) and not branch_value.strip()))
    ) or branch is not None
    pr_is_valid = pr_value is None or (
        isinstance(pr_value, int) and not isinstance(pr_value, bool) and pr_value > 0
    )
    if branch is not None or (
        isinstance(pr_value, int) and not isinstance(pr_value, bool) and pr_value > 0
    ):
        return "code", branch
    pr_is_known = "pr" in owner and pr_is_valid
    if branch_is_known and pr_is_known:
        return "data_or_ops", None
    return "unknown", None


def _valid_pull_requests(
    values: Sequence[Any] | None,
) -> tuple[list[_PullRequest] | None, bool]:
    if values is None:
        return None, False
    result: list[_PullRequest] = []
    complete = True
    for value in values:
        if not isinstance(value, dict):
            complete = False
            continue
        pr_row = cast(JsonObject, value)
        number_value = pr_row.get("number")
        if not isinstance(number_value, int) or isinstance(number_value, bool) or number_value < 1:
            complete = False
            continue
        branch_value = pr_row.get("headRefName")
        branch = branch_value if isinstance(branch_value, str) else None
        merged_at = pr_row.get("mergedAt")
        closed_at = pr_row.get("closedAt")
        merged = isinstance(merged_at, str) if "mergedAt" in pr_row else None
        closed = isinstance(closed_at, str) if "closedAt" in pr_row else None
        reviews_value = pr_row.get("reviews")
        reviews: tuple[JsonObject, ...] | None = None
        if isinstance(reviews_value, list):
            review_rows: list[JsonObject] = []
            for review in cast(list[Any], reviews_value):
                if isinstance(review, dict):
                    review_rows.append(cast(JsonObject, review))
                else:
                    complete = False
            reviews = tuple(review_rows)
            if len(reviews) != len(cast(list[Any], reviews_value)):
                complete = False
        else:
            complete = False
        if merged is None or closed is None:
            complete = False
        result.append(
            _PullRequest(
                number=number_value,
                head_branch=branch,
                merged=merged,
                closed=closed,
                reviews=reviews,
            )
        )
    return result, complete


def _datetime_in_period(value: object, since: date | None, until: date | None) -> bool | None:
    if since is None and until is None:
        return True
    parsed = _parse_created_at(value)
    if parsed is None:
        return None
    local_day = parsed.astimezone(TAIPEI).date()
    if since is not None and local_day < since:
        return False
    return not (until is not None and local_day > until)


def _read_changelog(
    path: Path | None,
    records: dict[str, _RunRecord],
    root_for: dict[str, str | None],
    selected_roots: set[str],
    since: date | None,
    until: date | None,
) -> JsonObject:
    empty: JsonObject = {
        "status": "UNKNOWN",
        "observed_interactive_confirmations": None,
        "attributed_to_selected_demands": {"value": None, "observed": 0, "status": "UNKNOWN"},
        "unattributed_or_unmatched_rows": None,
        "invalid_rows": None,
        "gap": "MERGE_CHANGELOG.jsonl was not supplied or is unavailable",
    }
    if path is None or path.is_symlink() or not path.is_file():
        return empty

    observed = 0
    linked = 0
    unmatched = 0
    invalid = 0
    missing_period_time = 0
    per_root: dict[str, int] = defaultdict(int)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return empty
    for line in lines:
        if not line.strip():
            continue
        try:
            row_value: Any = json.loads(line)
        except json.JSONDecodeError:
            invalid += 1
            continue
        if not isinstance(row_value, dict):
            invalid += 1
            continue
        row = cast(JsonObject, row_value)
        if row.get("authorization") != INTERACTIVE_AUTHORIZATION:
            continue
        in_period = _datetime_in_period(row.get("time_utc"), since, until)
        if in_period is False:
            continue
        if in_period is None:
            missing_period_time += 1
            continue
        observed += 1
        task_id = row.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            unmatched += 1
            continue
        root = root_for.get(task_id)
        if root is None:
            unmatched += 1
            continue
        if root in selected_roots:
            linked += 1
            per_root[root] += 1

    attribution_complete = invalid == 0 and unmatched == 0 and missing_period_time == 0
    status = "KNOWN" if invalid == 0 and missing_period_time == 0 else "PARTIAL"
    result: JsonObject = {
        "status": status,
        "observed_interactive_confirmations": observed if status == "KNOWN" else None,
        "observed_count": observed,
        "attributed_to_selected_demands": {
            "value": linked if attribution_complete else None,
            "observed": linked,
            "status": "KNOWN" if attribution_complete else "PARTIAL",
        },
        "unattributed_or_unmatched_rows": unmatched,
        "invalid_rows": invalid,
        "missing_period_time_rows": missing_period_time,
        "by_demand": dict(per_root),
        "gap": None
        if attribution_complete
        else "some interactive confirmations could not be dated or joined to a selected demand",
    }
    return result


def _pr_matches(
    demand_records: Sequence[_RunRecord], pull_requests: Sequence[_PullRequest]
) -> list[_PullRequest]:
    branches: set[str] = set()
    numbers: set[int] = set()
    for record in demand_records:
        state, branch = _association(record)
        if state == "code" and branch is not None:
            branches.add(branch)
        owner = record.owner
        if owner is not None:
            pr_value = owner.get("pr")
            if isinstance(pr_value, int) and not isinstance(pr_value, bool) and pr_value > 0:
                numbers.add(pr_value)
    return [
        pull_request
        for pull_request in pull_requests
        if pull_request.number in numbers
        or (pull_request.head_branch is not None and pull_request.head_branch in branches)
    ]


def _branch_merged_status(
    records: Sequence[_RunRecord],
    pull_requests: list[_PullRequest] | None,
    pull_requests_complete: bool,
    git_branch_status: dict[str, bool | None] | None,
) -> tuple[bool | None, list[_PullRequest]]:
    branches: set[str] = set()
    has_pr_number = False
    for record in records:
        state, branch = _association(record)
        if state == "code" and branch is not None:
            branches.add(branch)
        if record.owner is not None:
            pr_value = record.owner.get("pr")
            if isinstance(pr_value, int) and not isinstance(pr_value, bool) and pr_value > 0:
                has_pr_number = True

    if pull_requests is not None:
        matches = _pr_matches(records, pull_requests)
        if matches:
            if any(pull_request.merged is True for pull_request in matches):
                return True, matches
            if not pull_requests_complete or any(
                pull_request.merged is None for pull_request in matches
            ):
                return None, matches
            return False, matches
        if git_branch_status is not None and branches:
            states = [git_branch_status.get(branch) for branch in branches]
            if any(state is True for state in states):
                return True, matches
            if states and all(state is False for state in states):
                return False, matches
        return None, matches

    if git_branch_status is not None and branches:
        states = [git_branch_status.get(branch) for branch in branches]
        if any(state is True for state in states):
            return True, []
        if states and all(state is False for state in states):
            return False, []
    if has_pr_number:
        return None, []
    return None, []


def calculate_metrics(
    scratch_root: Path,
    *,
    since: str | None = None,
    until: str | None = None,
    changelog_path: Path | None = None,
    pull_requests: Sequence[Any] | None = None,
    pull_requests_complete: bool = True,
    owner_login: str | None = None,
    git_branch_status: dict[str, bool | None] | None = None,
) -> JsonObject:
    """Calculate demand metrics using only the supplied filesystem inputs."""

    start = _parse_day(since, "--since")
    end = _parse_day(until, "--until")
    if start is not None and end is not None and start > end:
        raise ValueError("--since must be on or before --until")
    grouped, roots_scanned, scan_issues = _collect_record_paths(scratch_root)
    records, duplicate_codes = _build_records(grouped)
    memo: dict[str, str | None] = {}
    root_for = {code: _resolve_root(code, records, memo, set()) for code in records}

    def in_period(day: date) -> bool:
        return (start is None or day >= start) and (end is None or day <= end)

    candidates_in_period = {
        code for code, record in records.items() if any(in_period(day) for day in record.days)
    }
    known_roots = {
        code for code in records if root_for[code] == code and in_period(records[code].day)
    }
    unknown_lineage_codes = {code for code in candidates_in_period if root_for[code] is None}
    duplicate_codes_in_period = sum(
        1 for code in candidates_in_period if records[code].issue == "conflicting owner records"
    )
    selected_roots = known_roots
    root_members: dict[str, list[_RunRecord]] = defaultdict(list)
    for code, root in root_for.items():
        if root in selected_roots and records[code].day <= (end or date.max):
            root_members[root].append(records[code])

    categories: dict[str, str] = {}
    category_observed = {"code": 0, "data_or_ops": 0, "unknown": 0}
    demand_release: dict[str, bool] = {}
    branch_states: dict[str, bool | None] = {}
    matched_prs: dict[str, list[_PullRequest]] = {}
    pr_values, pr_data_valid = _valid_pull_requests(pull_requests)
    if pull_requests is None:
        pr_values = None
        pr_data_valid = False
    pr_complete = pr_values is not None and pull_requests_complete and pr_data_valid
    blocked_proxy_demands = 0
    blocked_proxy_denominator = 0
    branch_demand_count = 0
    branch_not_merged_observed = 0
    branch_state_unknown = 0
    pr_merge_events = 0
    owner_decisions = 0
    owner_decisions_unknown = 0
    for root in sorted(selected_roots):
        members = sorted(root_members.get(root, []), key=lambda item: item.day)
        associations = [_association(record)[0] for record in members]
        if "code" in associations:
            category = "code"
        elif associations and all(state == "data_or_ops" for state in associations):
            category = "data_or_ops"
        else:
            category = "unknown"
        categories[root] = category
        category_observed[category] += 1
        demand_release[root] = any(record.released for record in members)
        if category == "code":
            branch_demand_count += 1
            branch_merged, matches = _branch_merged_status(
                members, pr_values, pr_complete, git_branch_status
            )
            branch_states[root] = branch_merged
            if branch_merged is None:
                branch_state_unknown += 1
            elif not branch_merged:
                branch_not_merged_observed += 1
            matched_prs[root] = matches
            if matches:
                if any(pr.closed is True and pr.merged is False for pr in matches):
                    blocked_proxy_denominator += 1
                    if not any(pr.merged is True for pr in matches):
                        blocked_proxy_demands += 1
                elif any(pr.merged is True for pr in matches):
                    blocked_proxy_denominator += 1
            elif pr_complete:
                # A branch with no PR is unresolved for the closed-unmerged proxy.
                pass
            if matches:
                for pr in matches:
                    if pr.merged is True:
                        pr_merge_events += 1
                    if owner_login is None or pr.reviews is None:
                        owner_decisions_unknown += 1
                        continue
                    owner_decisions += sum(
                        1
                        for review in pr.reviews
                        if isinstance(review.get("author"), dict)
                        and isinstance(review["author"].get("login"), str)
                        and review["author"]["login"].casefold() == owner_login.casefold()
                        and isinstance(review.get("state"), str)
                        and review["state"].upper() in DECISION_REVIEW_STATES
                    )

    denominator_complete = (
        not unknown_lineage_codes and duplicate_codes_in_period == 0 and not scan_issues
    )
    category_complete = denominator_complete and category_observed["unknown"] == 0
    denominator_value: int | None = len(known_roots) if denominator_complete else None
    type_output: dict[str, object] = {}
    for category in ("code", "data_or_ops"):
        type_output[category] = {
            "value": category_observed[category] if category_complete else None,
            "observed": category_observed[category],
            "status": "KNOWN" if category_complete else "PARTIAL",
        }
    type_output["unknown"] = {
        "value": category_observed["unknown"] + len(unknown_lineage_codes),
        "observed": category_observed["unknown"] + len(unknown_lineage_codes),
        "status": "KNOWN" if not scan_issues else "PARTIAL",
    }

    observed_continuations = sum(
        1 for code in candidates_in_period if _continuation(records[code])[0] == "child"
    )
    continuation_unknown = sum(
        1 for code in candidates_in_period if _continuation(records[code])[0] == "unknown"
    )
    selected_continuations = sum(
        1
        for code in candidates_in_period
        if root_for.get(code) in selected_roots and root_for.get(code) != code
    )
    roots_with_continuations = sum(
        1
        for root in selected_roots
        if any(
            code != root
            and root_for.get(code) == root
            and any(in_period(day) for day in records[code].days)
            for code in records
        )
    )

    branch_not_merged_value = (
        branch_not_merged_observed if category_complete and branch_state_unknown == 0 else None
    )
    branch_not_merged_rate = (
        branch_not_merged_observed / branch_demand_count
        if branch_not_merged_value is not None and branch_demand_count > 0
        else None
    )
    released_count = sum(1 for released in demand_release.values() if released)
    released_rate = (
        released_count / denominator_value
        if denominator_value is not None and denominator_value > 0
        else None
    )

    changelog = _read_changelog(changelog_path, records, root_for, selected_roots, start, end)
    changelog_linked: JsonObject | None = None
    linked_raw = changelog["attributed_to_selected_demands"]
    if isinstance(linked_raw, dict):
        changelog_linked = cast(JsonObject, linked_raw)
    linked_value: int | None = None
    if changelog_linked is not None and isinstance(changelog_linked.get("value"), int):
        linked_value = changelog_linked["value"]
    confirmation_observed = 0
    if changelog_linked is not None and isinstance(changelog_linked.get("observed"), int):
        confirmation_observed = changelog_linked["observed"]

    owner_intervention_complete = (
        pr_complete
        and owner_login is not None
        and owner_decisions_unknown == 0
        and linked_value is not None
        and category_complete
    )
    owner_intervention_observed = pr_merge_events + owner_decisions + confirmation_observed
    owner_intervention_value = (
        pr_merge_events + owner_decisions + linked_value
        if owner_intervention_complete and linked_value is not None
        else None
    )
    owner_intervention_average = (
        owner_intervention_value / denominator_value
        if owner_intervention_value is not None
        and denominator_value is not None
        and denominator_value > 0
        else None
    )

    blocked_rate = (
        blocked_proxy_demands / blocked_proxy_denominator
        if pr_complete and blocked_proxy_denominator > 0
        else None
    )
    if pr_values is None:
        blocked_status = "UNKNOWN"
    elif not pr_complete:
        blocked_status = "PARTIAL"
    elif blocked_proxy_denominator == 0:
        blocked_status = "UNKNOWN"
    else:
        blocked_status = "PROXY"

    gaps: list[str] = []
    if scan_issues:
        gaps.extend(scan_issues)
    if unknown_lineage_codes:
        gaps.append(f"{len(unknown_lineage_codes)} code records have unknown continuation lineage")
    if category_observed["unknown"]:
        gaps.append(
            f"{category_observed['unknown']} known demand roots lack "
            "branch/PR classification evidence"
        )
    if pr_values is None:
        gaps.append(
            "GitHub PR history is unavailable; branch merge status and PR decisions are UNKNOWN"
        )
    elif not pr_complete:
        gaps.append(
            "PR history is partial or one or more PR records lack required state/review fields"
        )
    if owner_login is None:
        gaps.append(
            "GitHub repository owner login is unavailable; Owner review decisions are UNKNOWN"
        )
    if changelog.get("status") != "KNOWN":
        gaps.append(str(changelog.get("gap") or "MERGE_CHANGELOG coverage is partial"))
    elif changelog_linked is not None and changelog_linked.get("status") != "KNOWN":
        gaps.append(
            "some formal database confirmations could not be linked to selected demand codes"
        )
    if blocked_status != "PROXY":
        gaps.append(
            "BLOCKED is not recorded directly; the closed-unmerged PR proxy "
            "is unavailable or incomplete"
        )
    else:
        gaps.append(
            "closed-unmerged PRs are only a BLOCKED proxy and do not prove "
            "a recorded BLOCKED outcome"
        )
    gaps.append(
        "Owner actions count merged PRs, repository-owner review decisions, and "
        "formal database confirmations; other decisions/comments are not observed"
    )

    report: JsonObject = {
        "metric_version": "MTR2",
        "period": {
            "since": start.strftime("%Y%m%d") if start else None,
            "until": end.strftime("%Y%m%d") if end else None,
            "guard_roots_scanned": roots_scanned,
        },
        "denominator": {
            "value": denominator_value,
            "known_root_demands": len(known_roots),
            "candidate_codes_in_period": len(candidates_in_period),
            "unknown_lineage_codes": len(unknown_lineage_codes),
            "status": "KNOWN" if denominator_complete else "UNKNOWN",
            "definition": "unique original demand codes after resolving continued_from chains",
        },
        "demand_counts": type_output,
        "continuations": {
            "observed_links_in_period": observed_continuations,
            "linked_to_selected_demands": selected_continuations,
            "demands_with_continuations": roots_with_continuations,
            "unknown_lineage_codes": continuation_unknown,
            "status": "KNOWN" if continuation_unknown == 0 and not scan_issues else "PARTIAL",
        },
        "branch_outcomes": {
            "code_demands_with_branch_or_pr": branch_demand_count if category_complete else None,
            "code_demands_with_branch_or_pr_observed": branch_demand_count,
            "not_merged": branch_not_merged_value,
            "not_merged_observed": branch_not_merged_observed,
            "not_merged_rate": branch_not_merged_rate,
            "status": "KNOWN" if branch_not_merged_value is not None else "UNKNOWN",
            "definition": (
                "code demands with a branch/PR and no observed merged PR or merged Git ancestry"
            ),
        },
        "released": {
            "count": released_count if denominator_complete else None,
            "observed_count": released_count,
            "rate": released_rate,
            "status": "KNOWN" if denominator_complete else "PARTIAL",
        },
        "blocked_estimate": {
            "count": blocked_proxy_demands if blocked_status == "PROXY" else None,
            "resolved_pr_demands": blocked_proxy_denominator if blocked_status == "PROXY" else None,
            "rate": blocked_rate,
            "status": blocked_status,
            "definition": (
                "demands with a closed unmerged PR and no merged PR, divided by "
                "code demands with a closed or merged PR"
            ),
        },
        "formal_database_confirmations": changelog,
        "owner_interventions": {
            "count": owner_intervention_value,
            "observed_count": owner_intervention_observed,
            "average_per_demand": owner_intervention_average,
            "pr_merge_events_observed": pr_merge_events,
            "owner_review_decisions_observed": owner_decisions,
            "formal_database_confirmations_observed": confirmation_observed,
            "status": "KNOWN" if owner_intervention_complete else "UNKNOWN",
            "definition": (
                "one per merged PR + Owner APPROVED/CHANGES_REQUESTED reviews "
                "+ interactive database confirmations"
            ),
            "gap": (
                "free-form decisions or discussions outside GitHub reviews "
                "and the formal changelog are not counted"
            ),
        },
        "coverage": {
            "demand_codes_scanned": len(records),
            "duplicate_code_conflicts": duplicate_codes,
            "invalid_or_missing_owner_records": sum(
                1
                for record in records.values()
                if record.owner is None
                or _association(record)[0] == "unknown"
                or _continuation(record)[0] == "unknown"
            ),
            "pr_history_available": pr_values is not None,
            "pr_history_complete": pr_complete,
            "owner_login_available": owner_login is not None,
            "git_branch_status_available": git_branch_status is not None,
            "scan_issues": len(scan_issues),
        },
        "gaps": list(dict.fromkeys(gaps)),
    }
    # Round-trip before JSON serialization so the emitted shape contains only JSON values.
    serialized: Any = json.loads(json.dumps(report, ensure_ascii=False))
    return cast(JsonObject, serialized)


def _run_json_command(arguments: list[str], cwd: Path) -> Any | None:
    try:
        result = subprocess.run(
            arguments,
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    try:
        parsed: Any = json.loads(result.stdout)
        return parsed
    except json.JSONDecodeError:
        return None


def _load_pr_history(
    repo_root: Path,
) -> tuple[Sequence[Any] | None, bool, str | None]:
    owner_value = _run_json_command(["gh", "repo", "view", "--json", "owner"], repo_root)
    owner_login: str | None = None
    if isinstance(owner_value, dict):
        owner_payload = cast(JsonObject, owner_value).get("owner")
        if isinstance(owner_payload, dict):
            owner = cast(JsonObject, owner_payload)
            if isinstance(owner.get("login"), str):
                owner_login = owner["login"]
    pr_value = _run_json_command(
        [
            "gh",
            "pr",
            "list",
            "--state",
            "all",
            "--limit",
            "1000",
            "--json",
            "number,headRefName,mergedAt,closedAt,reviews",
        ],
        repo_root,
    )
    if not isinstance(pr_value, list):
        return None, False, owner_login
    pull_request_rows = cast(list[Any], pr_value)
    return pull_request_rows, len(pull_request_rows) < 1000, owner_login


def _git_branch_status(repo_root: Path, branches: set[str]) -> dict[str, bool | None] | None:
    target = "refs/remotes/origin/main"
    try:
        target_check = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", target],
            cwd=repo_root,
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if target_check.returncode != 0:
        return None
    result: dict[str, bool | None] = {}
    for branch in branches:
        if "\0" in branch or branch.startswith("-"):
            result[branch] = None
            continue
        ref_options = (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}")
        ref: str | None = None
        for candidate in ref_options:
            try:
                found = subprocess.run(
                    ["git", "rev-parse", "--verify", "--quiet", candidate],
                    cwd=repo_root,
                    check=False,
                    capture_output=True,
                    text=True,
                )
            except OSError:
                result[branch] = None
                ref = None
                break
            if found.returncode == 0:
                ref = candidate
                break
        if ref is None:
            result.setdefault(branch, None)
            continue
        try:
            ancestry = subprocess.run(
                ["git", "merge-base", "--is-ancestor", ref, target],
                cwd=repo_root,
                check=False,
                capture_output=True,
                text=True,
            )
        except OSError:
            result[branch] = None
            continue
        result[branch] = ancestry.returncode == 0 if ancestry.returncode in (0, 1) else None
    return result


def _read_pr_fixture(path: Path) -> tuple[Sequence[Any] | None, bool, str | None]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("PR history JSON must be an existing regular file")
    value: Any = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(value, list):
        return cast(list[Any], value), True, None
    if isinstance(value, dict):
        fixture = cast(JsonObject, value)
        rows = fixture.get("pull_requests")
        complete = fixture.get("complete")
        owner_login = fixture.get("owner_login")
        if not isinstance(rows, list) or not isinstance(complete, bool):
            raise ValueError("PR history JSON object requires pull_requests and complete")
        if owner_login is not None and not isinstance(owner_login, str):
            raise ValueError("owner_login must be a string or null")
        return cast(list[Any], rows), complete, owner_login
    raise ValueError("PR history JSON must be an array or object")


def _git_revision(repo_root: Path, revision: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", revision],
            cwd=repo_root,
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _source_identity(repo_root: Path, changelog_path: Path) -> dict[str, object]:
    changelog_digest: str | None = None
    if not changelog_path.is_symlink() and changelog_path.is_file():
        try:
            changelog_digest = hashlib.sha256(changelog_path.read_bytes()).hexdigest()
        except OSError:
            changelog_digest = None
    return {
        "observed_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "repo_head": _git_revision(repo_root, "HEAD"),
        "origin_main": _git_revision(repo_root, "refs/remotes/origin/main"),
        "merge_changelog_sha256": changelog_digest,
    }


def _format_count(value: object) -> str:
    return (
        str(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else "UNKNOWN"
    )


def _format_metric(value: object, observed: object) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _format_count(value)
    return f"UNKNOWN (observed {_format_count(observed)})"


def render_markdown(report: JsonObject) -> str:
    period = report["period"]
    denominator = report["denominator"]
    demand_counts = report["demand_counts"]
    continuations = report["continuations"]
    branch_outcomes = report["branch_outcomes"]
    released = report["released"]
    blocked = report["blocked_estimate"]
    confirmations = report["formal_database_confirmations"]
    interventions = report["owner_interventions"]
    if not all(
        isinstance(value, dict)
        for value in (
            period,
            denominator,
            demand_counts,
            continuations,
            branch_outcomes,
            released,
            blocked,
            confirmations,
            interventions,
        )
    ):
        raise ValueError("internal metrics shape is invalid")
    code = demand_counts["code"]
    data = demand_counts["data_or_ops"]
    unknown = demand_counts["unknown"]
    if not all(isinstance(value, dict) for value in (code, data, unknown)):
        raise ValueError("internal demand counts shape is invalid")
    since_value = period.get("since") or "all"
    until_value = period.get("until") or "latest"
    source_raw = report.get("source_identity")
    source_identity = cast(JsonObject, source_raw) if isinstance(source_raw, dict) else None
    observed_at = (
        source_identity.get("observed_at_utc") if isinstance(source_identity, dict) else None
    )
    repo_head = source_identity.get("repo_head") if isinstance(source_identity, dict) else None
    selected_confirmations = confirmations.get("attributed_to_selected_demands")
    selected_confirmation_attribution = (
        _format_count(cast(JsonObject, selected_confirmations).get("value"))
        if isinstance(selected_confirmations, dict)
        else "UNKNOWN"
    )
    branch_not_merged_metric = _format_metric(
        branch_outcomes.get("not_merged"), branch_outcomes.get("not_merged_observed")
    )
    branch_demand_metric = _format_count(
        branch_outcomes.get("code_demands_with_branch_or_pr_observed")
    )
    released_metric = _format_metric(released.get("count"), released.get("observed_count"))
    lines = [
        "# MSA v2 demand metrics (MTR2)",
        "",
        f"Period: {since_value} to {until_value}",
        f"Observed at UTC: {observed_at or 'UNKNOWN'}; source commit: {repo_head or 'UNKNOWN'}.",
        f"Denominator: {_format_count(denominator.get('value'))} ({denominator.get('status')}); "
        f"known original demands={denominator.get('known_root_demands')}, "
        f"unknown lineage codes={denominator.get('unknown_lineage_codes')}.",
        "",
        "| Measure | code | data_or_ops | UNKNOWN / overall |",
        "|---|---:|---:|---:|",
        f"| Original demand count | {_format_metric(code.get('value'), code.get('observed'))} | "
        f"{_format_metric(data.get('value'), data.get('observed'))} | "
        f"{_format_count(unknown.get('value'))} |",
        f"| Continuation links | {continuations.get('linked_to_selected_demands')} | — | "
        f"observed in period: {continuations.get('observed_links_in_period')} |",
        f"| Branch/PR not merged | "
        f"{branch_not_merged_metric} | — | "
        f"observed branch demands={branch_demand_metric}; "
        f"rate: {_format_rate(branch_outcomes.get('not_merged_rate'))} |",
        f"| Released | — | — | {released_metric}; rate: {_format_rate(released.get('rate'))} |",
        f"| BLOCKED proxy | {_format_count(blocked.get('count'))} | — | "
        f"resolved PR demands={_format_count(blocked.get('resolved_pr_demands'))}; "
        f"rate: {_format_rate(blocked.get('rate'))}; status={blocked.get('status')} |",
        f"| Formal database confirmations | — | — | "
        f"{_format_count(confirmations.get('observed_interactive_confirmations'))} observed; "
        f"selected-demand attribution={selected_confirmation_attribution} |",
        f"| Owner interventions | — | — | "
        f"{_format_metric(interventions.get('count'), interventions.get('observed_count'))}; "
        f"observed={interventions.get('observed_count')}; status={interventions.get('status')} |",
        "",
        "## Coverage gaps",
        "",
    ]
    gaps = report.get("gaps")
    if isinstance(gaps, list) and gaps:
        lines.extend(f"- {item}" for item in cast(list[Any], gaps))
    else:
        lines.append("- None reported.")
    lines.append("")
    return "\n".join(lines)


def _format_rate(value: object) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "UNKNOWN"
    return f"{value:.1%}"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only MSA v2 process metrics grouped by original msa_start demand code."
    )
    parser.add_argument("--scratch-root", type=Path, required=True)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--changelog", type=Path)
    parser.add_argument("--pr-history-json", type=Path)
    parser.add_argument("--owner-login")
    parser.add_argument("--since")
    parser.add_argument("--until")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv, namespace=_Arguments())
    repo_root = args.repo.resolve()
    changelog_path = args.changelog or repo_root / "data" / "databases" / "MERGE_CHANGELOG.jsonl"
    owner_login = args.owner_login
    pr_history: Sequence[Any] | None
    pr_history_complete: bool
    if args.pr_history_json is not None:
        try:
            pr_history, pr_history_complete, fixture_owner = _read_pr_fixture(args.pr_history_json)
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        if owner_login is None:
            owner_login = fixture_owner
    else:
        pr_history, pr_history_complete, detected_owner = _load_pr_history(repo_root)
        if owner_login is None:
            owner_login = detected_owner

    grouped, _, _ = _collect_record_paths(args.scratch_root)
    records, _ = _build_records(grouped)
    branches: set[str] = set()
    for record in records.values():
        association, branch = _association(record)
        if association == "code" and branch is not None:
            branches.add(branch)
    branch_status = _git_branch_status(repo_root, branches)
    try:
        report = calculate_metrics(
            args.scratch_root,
            since=args.since,
            until=args.until,
            changelog_path=changelog_path,
            pull_requests=pr_history,
            pull_requests_complete=pr_history_complete,
            owner_login=owner_login,
            git_branch_status=branch_status,
        )
    except (OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    report["source_identity"] = _source_identity(repo_root, changelog_path)
    if args.format == "json":
        print(
            json.dumps(
                json.loads(json.dumps(report, ensure_ascii=False)),
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(render_markdown(report), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
