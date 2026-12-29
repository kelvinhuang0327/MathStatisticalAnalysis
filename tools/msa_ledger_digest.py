"""Build a compact, deduplicated summary for the MSA handover ledger."""

# ruff: noqa: RUF001 -- Traditional Chinese alert strings are user-facing.

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from urllib.parse import urlsplit

PR_CI_HISTORY_MAX_RECORDS = 512
PR_CI_HISTORY_MAX_BYTES = 64 * 1024
PR_CI_HISTORY_MAX_INPUT_RECORDS = 2048
PR_CI_HISTORY_MAX_REPOSITORY_CHARS = 140
PR_CI_HISTORY_TTL = timedelta(days=365)
# Match the existing PR-detail cache freshness window. The observation time is
# carried by the PR detail itself; reading a cached row never refreshes it.
PR_CI_HISTORY_SOURCE_MAX_AGE = timedelta(hours=1)
PR_CI_HISTORY_STATUSES: frozenset[str] = frozenset(
    {"PASS", "FAIL", "CANCELLED", "SKIPPED", "PENDING", "MISSING"}
)
PR_CI_HISTORY_REASONS: dict[str, str] = {
    "PASS": "CHECKS_SUCCESS",
    "FAIL": "CHECK_FAILURE",
    "CANCELLED": "CHECK_CANCELLED",
    "SKIPPED": "CHECK_SKIPPED",
    "PENDING": "CHECK_PENDING",
    "MISSING": "NO_CHECKS",
}
_PR_CI_HISTORY_HEAD = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_PR_CI_HISTORY_REPOSITORY = re.compile(r"^[a-z0-9_.-]+/[a-z0-9_.-]+$")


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


def _ci_head_oid(pr: dict[str, Any] | None, *, stale: bool) -> str | None:
    head, reason = _ci_head_assessment(pr, stale=stale)
    return head if reason is None else None


def _ci_head_assessment(pr: dict[str, Any] | None, *, stale: bool) -> tuple[str | None, str | None]:
    if stale or pr is None:
        return None, "STALE_EVIDENCE" if stale else "HEAD_MISSING"
    head = pr.get("headRefOid")
    if head is None or (isinstance(head, str) and not head.strip()):
        return None, "HEAD_MISSING"
    if not isinstance(head, str):
        return None, "MALFORMED_EVIDENCE"
    checks_head = pr.get("checksHeadOid")
    if checks_head is not None:
        if not isinstance(checks_head, str) or not checks_head.strip():
            return None, "MALFORMED_EVIDENCE"
        if checks_head != head:
            return None, "HEAD_MISMATCH"
    return head, None


def _ci_assessment(pr: dict[str, Any] | None, *, stale: bool, linked: bool) -> tuple[str, str]:
    if stale:
        return "UNKNOWN", "STALE_EVIDENCE"
    if pr is None:
        return "UNKNOWN", "PR_NOT_RESOLVED" if linked else "NO_LINKED_PR"
    if pr.get("prDetailsStatus") == "SUMMARY":
        return "UNKNOWN", "SUMMARY_ONLY"
    head, head_error = _ci_head_assessment(pr, stale=False)
    if head is None:
        return "UNKNOWN", head_error or "HEAD_MISSING"
    if "statusCheckRollup" not in pr or pr.get("statusCheckRollup") is None:
        return "MISSING", "NO_CHECKS"
    checks = pr.get("statusCheckRollup")
    if not isinstance(checks, list):
        return "UNKNOWN", "MALFORMED_EVIDENCE"
    if not checks:
        return "MISSING", "NO_CHECKS"
    typed_checks: list[dict[str, Any]] = []
    for check in cast(list[object], checks):
        if not isinstance(check, dict):
            return "UNKNOWN", "MALFORMED_EVIDENCE"
        typed_checks.append(cast(dict[str, Any], check))
    for check in typed_checks:
        check_heads: list[str] = []
        for field in ("headRefOid", "headSha"):
            check_head = check.get(field)
            if check_head is None:
                continue
            if not isinstance(check_head, str) or not check_head.strip():
                return "UNKNOWN", "MALFORMED_EVIDENCE"
            check_heads.append(check_head)
        if len(set(check_heads)) > 1 or any(check_head != head for check_head in check_heads):
            return "UNKNOWN", "HEAD_MISMATCH"
        status = check.get("status")
        if not isinstance(status, str) or not status.strip():
            return "UNKNOWN", "MALFORMED_EVIDENCE"
        conclusion = check.get("conclusion")
        if conclusion is not None and not isinstance(conclusion, str):
            return "UNKNOWN", "MALFORMED_EVIDENCE"
    conclusions = {check.get("conclusion") for check in typed_checks}
    if "FAILURE" in conclusions or "TIMED_OUT" in conclusions:
        return "FAIL", "CHECK_FAILURE"
    if "CANCELLED" in conclusions or "CANCELED" in conclusions:
        return "CANCELLED", "CHECK_CANCELLED"
    if "SKIPPED" in conclusions:
        return "SKIPPED", "CHECK_SKIPPED"
    if any(check.get("status") != "COMPLETED" for check in typed_checks):
        return "PENDING", "CHECK_PENDING"
    if all(check.get("conclusion") == "SUCCESS" for check in typed_checks):
        return "PASS", "CHECKS_SUCCESS"
    return "UNKNOWN", "UNKNOWN_CONCLUSION"


def _closure_status(task_status: str) -> str:
    """Keep the Guard task outcome separate from its GitHub delivery state."""
    normalized = _canonical_task_status(task_status)
    if normalized == "IN_PROGRESS":
        return "OPEN"
    return "UNKNOWN" if normalized == "OTHER_OR_UNKNOWN" else normalized


def _canonical_task_status(task_status: str) -> str:
    raw = task_status.strip()
    aliases = {
        "COMPLETED": "COMPLETED",
        "已完成": "COMPLETED",
        "PARTIAL": "PARTIAL",
        "部分完成": "PARTIAL",
        "BLOCKED": "BLOCKED",
        "FAILED": "FAILED",
        "IN_PROGRESS": "IN_PROGRESS",
        "進行中": "IN_PROGRESS",
        "CLOSED": "CLOSED",
        "已結案": "CLOSED",
        "RELEASED": "RELEASED",
        "已釋放": "RELEASED",
        "HISTORICAL_UNCONFIRMED": "HISTORICAL_UNCONFIRMED",
        "歷史未確認": "HISTORICAL_UNCONFIRMED",
        "UNAVAILABLE": "UNAVAILABLE",
        "查不到": "UNAVAILABLE",
    }
    return aliases.get(raw.upper(), aliases.get(raw, "OTHER_OR_UNKNOWN"))


_REPLACEMENT_REFERENCE = re.compile(
    r"\b(?P<relation>superseded\s+by|supersedes)\s+"
    r"(?:(?P<repository>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\s*)?#(?P<number>[1-9][0-9]*)\b",
    re.IGNORECASE,
)


def _repository_slug(pr: dict[str, Any]) -> str | None:
    repository = pr.get("repository")
    if isinstance(repository, str) and repository.strip():
        return repository.strip().casefold()
    base_repository = pr.get("baseRepository")
    if isinstance(base_repository, dict):
        name = cast(dict[str, object], base_repository).get("nameWithOwner")
        if isinstance(name, str) and name.strip():
            return name.strip().casefold()
    url = pr.get("url")
    if not isinstance(url, str):
        return None
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc.casefold() != "github.com":
        return None
    pieces = [piece for piece in parsed.path.split("/") if piece]
    if len(pieces) < 4 or pieces[2] != "pull":
        return None
    return f"{pieces[0]}/{pieces[1]}".casefold()


def parse_replacement_references(body: object) -> list[dict[str, object]]:
    """Keep only explicit replacement links; never persist an entire PR body."""
    if not isinstance(body, str):
        return []
    return [
        {
            "relation": " ".join(match.group("relation").casefold().split()),
            "number": int(match.group("number")),
            "repository": match.group("repository"),
        }
        for match in _REPLACEMENT_REFERENCE.finditer(body)
    ]


def _replacement_references(pr: dict[str, Any], relation: str) -> list[tuple[int, str | None]]:
    snapshot = pr.get("replacementReferences")
    if isinstance(snapshot, list):
        expected = " ".join(relation.casefold().split())
        references: list[tuple[int, str | None]] = []
        for item in cast(list[object], snapshot):
            if not isinstance(item, dict):
                continue
            reference = cast(dict[str, object], item)
            relation_value = reference.get("relation")
            number = _number(reference.get("number"))
            repository = reference.get("repository")
            if (
                isinstance(relation_value, str)
                and " ".join(relation_value.casefold().split()) == expected
                and number is not None
                and (repository is None or isinstance(repository, str))
            ):
                references.append((number, repository if isinstance(repository, str) else None))
        return references

    body = pr.get("body")
    if not isinstance(body, str):
        return []
    expected = relation.casefold()
    return [
        (int(match.group("number")), match.group("repository"))
        for match in _REPLACEMENT_REFERENCE.finditer(body)
        if " ".join(match.group("relation").casefold().split()) == expected
    ]


def _resolve_replacement(
    original: dict[str, Any],
    prs: list[dict[str, Any]],
    by_number: dict[int, dict[str, Any]],
    ambiguous_numbers: set[int],
    *,
    stale: bool,
) -> tuple[int | None, str]:
    if stale:
        return None, "UNKNOWN"
    original_number = original.get("number")
    if not isinstance(original_number, int) or isinstance(original_number, bool):
        return None, "UNKNOWN"
    if original.get("state") != "CLOSED":
        return None, "NOT_INDICATED"
    if not isinstance(original.get("body"), str) and not isinstance(
        original.get("replacementReferences"), list
    ):
        return None, "UNKNOWN"
    if original.get("replacementReferencesStatus") == "UNKNOWN":
        return None, "UNKNOWN"

    forward = _replacement_references(original, "superseded by")
    reciprocal = [
        (candidate, target)
        for candidate in prs
        for target in _replacement_references(candidate, "supersedes")
        if target[0] == original_number
    ]
    if not forward and not reciprocal:
        return None, "NOT_INDICATED"
    if len(forward) != 1 or len(reciprocal) != 1:
        return None, "UNKNOWN"

    successor_number, forward_repository = forward[0]
    successor, reciprocal_target = reciprocal[0]
    if successor_number != successor.get("number"):
        return None, "UNKNOWN"
    if successor_number == original_number or successor_number in ambiguous_numbers:
        return None, "UNKNOWN"
    if by_number.get(successor_number) is not successor:
        return None, "UNKNOWN"
    if reciprocal_target[0] != original_number:
        return None, "UNKNOWN"

    original_repository = _repository_slug(original)
    successor_repository = _repository_slug(successor)
    if (
        original_repository is None
        or successor_repository is None
        or original_repository != successor_repository
    ):
        return None, "UNKNOWN"
    for declared_repository in (forward_repository, reciprocal_target[1]):
        if (
            declared_repository is not None
            and declared_repository.casefold() != original_repository
        ):
            return None, "UNKNOWN"

    if successor.get("state") not in {"OPEN", "MERGED"}:
        return None, "UNKNOWN"
    successor_backlinks = _replacement_references(successor, "supersedes")
    if len(successor_backlinks) != 1 or successor_backlinks[0][0] != original_number:
        return None, "UNKNOWN"
    if _replacement_references(successor, "superseded by"):
        return None, "UNKNOWN"
    return successor_number, "VERIFIED"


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
    numbers, _ambiguous_numbers, branches, _ambiguous_branches = _unique_pr_lookup(prs)
    return numbers, branches


def _unique_pr_lookup(
    prs: list[dict[str, Any]],
) -> tuple[
    dict[int, dict[str, Any]],
    set[int],
    dict[str, dict[str, Any]],
    set[str],
]:
    numbers: dict[int, dict[str, Any]] = {}
    branches: dict[str, dict[str, Any]] = {}
    ambiguous_numbers: set[int] = set()
    ambiguous_branches: set[str] = set()
    for pr in prs:
        number = pr.get("number")
        if isinstance(number, int) and not isinstance(number, bool) and number > 0:
            if number in ambiguous_numbers:
                pass
            elif number in numbers:
                numbers.pop(number, None)
                ambiguous_numbers.add(number)
            else:
                numbers[number] = pr
        branch = pr.get("headRefName")
        if isinstance(branch, str) and branch:
            if branch in ambiguous_branches:
                continue
            if branch in branches:
                branches.pop(branch, None)
                ambiguous_branches.add(branch)
            else:
                branches[branch] = pr
    return numbers, ambiguous_numbers, branches, ambiguous_branches


def _number(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _history_repository(pr: dict[str, Any]) -> str | None:
    repository = _repository_slug(pr)
    if (
        repository is None
        or len(repository) > PR_CI_HISTORY_MAX_REPOSITORY_CHARS
        or _PR_CI_HISTORY_REPOSITORY.fullmatch(repository) is None
    ):
        return None
    return repository


def _pr_ci_history_identity(pr: dict[str, Any] | None) -> tuple[str, int, str] | None:
    if pr is None or pr.get("state") != "MERGED":
        return None
    number = _number(pr.get("number"))
    repository = _history_repository(pr)
    head, error = _ci_head_assessment(pr, stale=False)
    if number is None or repository is None or head is None or error is not None:
        return None
    normalized_head = head.casefold()
    if _PR_CI_HISTORY_HEAD.fullmatch(normalized_head) is None:
        return None
    return repository, number, normalized_head


def _history_key(record: dict[str, object]) -> tuple[str, int, str]:
    return (
        cast(str, record["repository"]),
        cast(int, record["pr_number"]),
        cast(str, record["head_oid"]),
    )


def _history_record(
    value: object, *, now: datetime
) -> tuple[dict[str, object] | None, datetime | None]:
    if not isinstance(value, dict):
        return None, None
    raw_record = cast(dict[object, object], value)
    if not all(isinstance(key, str) for key in raw_record):
        return None, None
    record_value = cast(dict[str, object], raw_record)
    repository = record_value.get("repository")
    number = _number(record_value.get("pr_number"))
    head = record_value.get("head_oid")
    status = record_value.get("status")
    reason = record_value.get("reason")
    observed_value = record_value.get("observed_at")
    if (
        not isinstance(repository, str)
        or len(repository) > PR_CI_HISTORY_MAX_REPOSITORY_CHARS
        or _PR_CI_HISTORY_REPOSITORY.fullmatch(repository) is None
        or number is None
        or not isinstance(head, str)
        or _PR_CI_HISTORY_HEAD.fullmatch(head.casefold()) is None
        or not isinstance(status, str)
        or status not in PR_CI_HISTORY_STATUSES
        or not isinstance(reason, str)
        or reason != PR_CI_HISTORY_REASONS.get(status)
        or record_value.get("source") != "DETAILED_MERGED_PR"
    ):
        return None, None
    observed = _time(observed_value)
    if observed is None or observed > now or now - observed > PR_CI_HISTORY_TTL:
        return None, None
    normalized: dict[str, object] = {
        "repository": repository.casefold(),
        "pr_number": number,
        "head_oid": head.casefold(),
        "status": status,
        "reason": reason,
        "observed_at": observed.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "source": "DETAILED_MERGED_PR",
    }
    return normalized, observed


def _load_pr_ci_history(
    previous: dict[str, Any], *, now: datetime
) -> tuple[dict[tuple[str, int, str], dict[str, object]], int]:
    raw = previous.get("pr_ci_history", [])
    if raw is None:
        return {}, 0
    if not isinstance(raw, list):
        return {}, 1
    raw_records = cast(list[object], raw)
    if len(raw_records) > PR_CI_HISTORY_MAX_INPUT_RECORDS:
        return {}, len(raw_records)
    grouped: dict[tuple[str, int, str], list[tuple[dict[str, object], datetime]]] = {}
    rejected = 0
    for value in raw_records:
        record, observed = _history_record(value, now=now)
        if record is None or observed is None:
            rejected += 1
            continue
        grouped.setdefault(_history_key(record), []).append((record, observed))

    result: dict[tuple[str, int, str], dict[str, object]] = {}
    for key, candidates in grouped.items():
        latest_time = max(observed for _record, observed in candidates)
        latest = [record for record, observed in candidates if observed == latest_time]
        if len({(record["status"], record["reason"]) for record in latest}) > 1:
            rejected += len(candidates)
            continue
        result[key] = latest[-1]
        rejected += len(candidates) - 1
    return result, rejected


def _new_pr_ci_history_record(
    pr: dict[str, Any] | None,
    *,
    status: str,
    reason: str,
    now: datetime,
) -> dict[str, object] | None:
    identity = _pr_ci_history_identity(pr)
    observed = _time(pr.get("prDetailObservedAt")) if pr is not None else None
    if (
        identity is None
        or pr is None
        or pr.get("prDetailsStatus") != "DETAILED"
        or status not in PR_CI_HISTORY_STATUSES
        or reason != PR_CI_HISTORY_REASONS.get(status)
        or observed is None
        or observed > now
        or now - observed > PR_CI_HISTORY_SOURCE_MAX_AGE
    ):
        return None
    repository, number, head = identity
    return {
        "repository": repository,
        "pr_number": number,
        "head_oid": head,
        "status": status,
        "reason": reason,
        "observed_at": observed.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "source": "DETAILED_MERGED_PR",
    }


def _bounded_pr_ci_history(
    records: dict[tuple[str, int, str], dict[str, object]],
) -> tuple[list[dict[str, object]], int, int]:
    ordered = sorted(
        records.values(),
        key=lambda record: (
            cast(str, record["observed_at"]),
            cast(str, record["repository"]),
            cast(int, record["pr_number"]),
            cast(str, record["head_oid"]),
        ),
    )
    evicted = 0
    while ordered:
        payload = json.dumps(ordered, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if (
            len(ordered) <= PR_CI_HISTORY_MAX_RECORDS
            and len(payload.encode("utf-8")) <= PR_CI_HISTORY_MAX_BYTES
        ):
            return ordered, evicted, len(payload.encode("utf-8"))
        ordered.pop(0)
        evicted += 1
    return [], evicted, 2


def _delivery_hint(*, next_step: str, delivery_status: str, pr_ci: str) -> str | None:
    step = next_step.casefold()
    waits_for_ci = "ci" in step and any(word in step for word in ("等", "wait", "pending", "通過"))
    if delivery_status == "MERGED" and pr_ci == "PASS" and waits_for_ci:
        return "交付證據已更新，待原線核對剩餘驗收"
    return None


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
    by_number, ambiguous_numbers, by_branch, ambiguous_branches = _unique_pr_lookup(prs or [])
    prior_pr_ci_history, rejected_prior_pr_ci_history = _load_pr_ci_history(previous, now=current)
    prior_history_records, prior_history_evictions, _prior_history_bytes = _bounded_pr_ci_history(
        prior_pr_ci_history
    )
    prior_pr_ci_history = {_history_key(record): record for record in prior_history_records}
    pr_ci_history = dict(prior_pr_ci_history)
    rows: list[dict[str, Any]] = []
    alert_map: dict[str, str] = {}
    recent: list[dict[str, Any]] = []

    for chain in chains:
        code = _text(chain.get("code"), "UNKNOWN")
        status = _text(chain.get("status"), "UNKNOWN").upper()
        branch = _text(chain.get("branch"))
        pr_number = _number(chain.get("pr"))
        original_pr_number = pr_number
        pr = by_number.get(pr_number) if pr_number is not None else None
        if pr_number is not None and pr_number in ambiguous_numbers:
            pr = None
        if pr_number is None and branch:
            pr = None if branch in ambiguous_branches else by_branch.get(branch)
            original_pr_number = _number(pr.get("number")) if pr is not None else None
        if pr_stale:
            pr = None
        last_activity = _time(chain.get("last_activity"))
        result = _full_text(chain.get("result"))
        linked = pr_number is not None or bool(branch)
        task_status = status
        merged_hint = _number(chain.get("merged_pr_number"))
        lineage_conflict = (
            merged_hint is not None
            and original_pr_number is not None
            and merged_hint != original_pr_number
        )
        effective_pr_number = original_pr_number
        effective_pr = pr
        if pr_stale:
            effective_pr_number = None
        replacement_number: int | None = None
        replacement_status = "NOT_INDICATED"
        if original_pr_number is not None and pr is not None:
            replacement_number, replacement_status = _resolve_replacement(
                pr,
                prs or [],
                by_number,
                ambiguous_numbers,
                stale=pr_stale,
            )
            if replacement_status == "VERIFIED" and replacement_number is not None:
                effective_pr_number = replacement_number
                effective_pr = by_number.get(replacement_number)
        elif original_pr_number is not None and pr is None and pr_stale:
            replacement_status = "UNKNOWN"
        elif original_pr_number is None and merged_hint is not None:
            hinted_pr = by_number.get(merged_hint)
            if not pr_stale and merged_hint not in ambiguous_numbers and hinted_pr is not None:
                if hinted_pr.get("state") == "MERGED":
                    effective_pr_number = merged_hint
                    effective_pr = hinted_pr
                else:
                    replacement_status = "UNKNOWN"
            else:
                replacement_status = "UNKNOWN"
        if (pr_number is not None and pr_number in ambiguous_numbers) or (
            pr_number is None and branch in ambiguous_branches
        ):
            replacement_status = "UNKNOWN"
        if lineage_conflict:
            effective_pr_number = None
            effective_pr = None
            replacement_number = None
            replacement_status = "UNKNOWN"
        effective_pr_state = (effective_pr or {}).get("state") or "UNKNOWN"
        delivery_status = _delivery_status(
            effective_pr, stale=pr_stale or lineage_conflict, linked=linked
        )
        pr_ci, pr_ci_reason = _ci_assessment(
            effective_pr,
            stale=pr_stale or lineage_conflict,
            linked=linked or lineage_conflict,
        )
        history_identity = _pr_ci_history_identity(effective_pr)
        historical_pr_ci = (
            prior_pr_ci_history.get(history_identity)
            if pr_ci_reason == "SUMMARY_ONLY"
            and not pr_stale
            and not lineage_conflict
            and history_identity is not None
            else None
        )
        new_history_record = _new_pr_ci_history_record(
            effective_pr,
            status=pr_ci,
            reason=pr_ci_reason,
            now=current,
        )
        if new_history_record is not None and not pr_stale and not lineage_conflict:
            history_key = _history_key(new_history_record)
            previous_record = pr_ci_history.get(history_key)
            new_observed = _time(new_history_record.get("observed_at"))
            old_observed = _time(previous_record.get("observed_at")) if previous_record else None
            if previous_record is None or (
                new_observed is not None
                and old_observed is not None
                and new_observed > old_observed
            ):
                pr_ci_history[history_key] = new_history_record
            elif (
                new_observed is not None
                and old_observed is not None
                and new_observed == old_observed
                and (new_history_record["status"], new_history_record["reason"])
                != (previous_record["status"], previous_record["reason"])
            ):
                # The same supposedly observed snapshot cannot support two
                # different conclusions. Remove it rather than choose a PASS.
                pr_ci_history.pop(history_key, None)
        next_by = _text(chain.get("next_by"))
        next_step = _text(chain.get("next_step"), "UNKNOWN")
        row = {
            "code": code,
            "target": _text(chain.get("target")),
            "status": task_status,
            "task_status": task_status,
            "closure_status": _closure_status(task_status),
            "next_by": next_by,
            "next_step": next_step,
            "last_activity": chain.get("last_activity") if last_activity else None,
            "handoff_count": chain.get("collapsed_rows", 0),
            "pr": original_pr_number,
            "original_pr": original_pr_number,
            "effective_pr": effective_pr_number,
            "replacement_pr": replacement_number,
            "replacement_status": replacement_status,
            "pr_state": (pr or {}).get("state") or "UNKNOWN",
            "effective_pr_state": effective_pr_state,
            "delivery_status": delivery_status,
            "branch": branch or None,
            "local_evidence": "RECORDED" if result else "UNKNOWN",
            "result": result or None,
            "pr_ci": pr_ci,
            "pr_ci_reason": pr_ci_reason,
            "pr_ci_head_oid": _ci_head_oid(effective_pr, stale=pr_stale or lineage_conflict),
            "historical_pr_ci": historical_pr_ci,
            "delivery_hint": _delivery_hint(
                next_step=next_step,
                delivery_status=delivery_status,
                pr_ci=pr_ci,
            ),
            "formal_data": "UNKNOWN",
            "ui_readback": "UNKNOWN",
        }
        rows.append(row)
        if last_activity is not None and current - timedelta(days=7) <= last_activity <= current:
            recent.append(row)

        canonical_status = _canonical_task_status(task_status)
        if canonical_status in {"BLOCKED", "FAILED", "PARTIAL"} or row["next_by"] == "owner":
            key = f"task:{code}:{canonical_status}:{row['next_step']}"
            alert_map[key] = f"{code}：{task_status}；下一步：{row['next_step']}"
        if effective_pr is not None and not pr_stale and not lineage_conflict:
            ci = pr_ci
            if ci == "FAIL":
                key = f"pr:{effective_pr_number}:ci-failed"
                alert_map[key] = f"PR #{effective_pr_number}：CI 失敗，需檢視"
            elif effective_pr.get("state") == "OPEN" and effective_pr.get("reviewDecision") in {
                "CHANGES_REQUESTED",
                "REVIEW_REQUIRED",
            }:
                key = f"pr:{effective_pr_number}:review:{effective_pr.get('reviewDecision')}"
                alert_map[key] = f"PR #{effective_pr_number}：{effective_pr.get('reviewDecision')}"

    valid_resource_statuses = {"PREVIEW_ONLY", "HOLD", "SAVE_FIRST", "CODE_REVIEW"}
    resource_rows: list[dict[str, Any]] = []
    for resource in resources:
        status_value = resource.get("status")
        status = (
            status_value
            if isinstance(status_value, str) and status_value in valid_resource_statuses
            else "HOLD"
        )
        reason_code = _text(
            resource.get("reason_code"),
            "UNCLASSIFIED_HOLD_REASON" if status == "HOLD" else "UNCLASSIFIED_RESOURCE_REASON",
        )
        evidence_value = resource.get("required_release_evidence")
        required_release_evidence = (
            [value.strip() for value in cast(list[str], evidence_value) if value.strip()]
            if isinstance(evidence_value, list)
            and all(isinstance(value, str) for value in cast(list[object], evidence_value))
            else []
        )
        if status == "HOLD" and not required_release_evidence:
            required_release_evidence = ["原始盤點列、精確路徑、任務身份與可追溯的解鎖證據"]
        item = {
            "code": _text(resource.get("code"), "UNKNOWN"),
            "path": _full_text(resource.get("path"), "UNKNOWN"),
            "status": status,
            "reason": _text(resource.get("reason"), "原因未知"),
            "reason_code": reason_code,
            "required_release_evidence": required_release_evidence,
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
    outcomes = [_canonical_task_status(str(row["task_status"])) for row in recent]
    closed_statuses = {"COMPLETED", "PARTIAL", "FAILED", "BLOCKED"}
    status_groups = {
        "COMPLETED": {"COMPLETED"},
        "PARTIAL": {"PARTIAL"},
        "BLOCKED": {"BLOCKED"},
        "FAILED": {"FAILED"},
        "IN_PROGRESS": {"IN_PROGRESS"},
        "HISTORICAL_UNCONFIRMED": {"HISTORICAL_UNCONFIRMED"},
        "CLOSED": {"CLOSED"},
        "RELEASED": {"RELEASED"},
        "UNAVAILABLE": {"UNAVAILABLE"},
    }
    status_counts = {
        label: sum(value in members for value in outcomes)
        for label, members in status_groups.items()
    }
    status_counts["OTHER_OR_UNKNOWN"] = outcomes.count("OTHER_OR_UNKNOWN")
    hold_reason_values = [
        resource["reason"]
        if isinstance(resource.get("reason"), str) and resource["reason"].strip()
        else "原因未知"
        for resource in resource_rows
        if resource["status"] == "HOLD"
    ]
    hold_reason_counts = dict(sorted(Counter(hold_reason_values).items()))
    hold_reason_rows = [resource for resource in resource_rows if resource["status"] == "HOLD"]
    hold_reason_codes: dict[str, dict[str, Any]] = {}
    for resource in hold_reason_rows:
        code = cast(str, resource["reason_code"])
        entry = hold_reason_codes.setdefault(
            code,
            {"count": 0, "required_release_evidence": set()},
        )
        entry["count"] += 1
        evidence = entry["required_release_evidence"]
        if isinstance(evidence, set):
            cast(set[str], evidence).update(cast(list[str], resource["required_release_evidence"]))
    hold_reason_denominator = len(hold_reason_rows)
    hold_reason_breakdown = {
        "denominator": hold_reason_denominator,
        "unclassified_count": cast(
            int,
            hold_reason_codes.get("UNCLASSIFIED_HOLD_REASON", {}).get("count", 0),
        ),
        "by_reason_code": {
            code: {
                "count": cast(int, entry["count"]),
                "ratio": (
                    cast(int, entry["count"]) / hold_reason_denominator
                    if hold_reason_denominator
                    else None
                ),
                "required_release_evidence": sorted(
                    cast(set[str], entry["required_release_evidence"])
                ),
            }
            for code, entry in sorted(hold_reason_codes.items())
        },
    }
    blocker_ownership = {
        state: {
            owner: sum(
                _canonical_task_status(str(row["task_status"])) == state and row["next_by"] == owner
                for row in recent
            )
            for owner in ("owner", "agent")
        }
        for state in ("BLOCKED", "FAILED")
    }
    for state in blocker_ownership:
        blocker_ownership[state]["unassigned"] = status_counts[state] - sum(
            blocker_ownership[state].values()
        )
    missing_next_step = sum(
        _canonical_task_status(str(row["task_status"])) in {"BLOCKED", "FAILED"}
        and row["next_step"] in {"", "UNKNOWN", "未填下一步"}
        for row in recent
    )
    pr_ci_history_records, history_capacity_evictions, pr_ci_history_bytes = _bounded_pr_ci_history(
        pr_ci_history
    )
    retained_pr_ci_history = {_history_key(record): record for record in pr_ci_history_records}
    for row in rows:
        historical = row.get("historical_pr_ci")
        if (
            isinstance(historical, dict)
            and _history_key(cast(dict[str, object], historical)) not in retained_pr_ci_history
        ):
            row["historical_pr_ci"] = None
    current_pr_ci_counts = dict(sorted(Counter(str(row["pr_ci"]) for row in recent).items()))
    current_pr_ci_reason_counts = dict(
        sorted(Counter(str(row["pr_ci_reason"]) for row in recent).items())
    )
    historical_pr_ci_rows = [row for row in recent if isinstance(row.get("historical_pr_ci"), dict)]
    historical_pr_ci_counts = dict(
        sorted(
            Counter(
                str(cast(dict[str, object], row["historical_pr_ci"])["status"])
                for row in historical_pr_ci_rows
            ).items()
        )
    )
    summary_only_count = current_pr_ci_reason_counts.get("SUMMARY_ONLY", 0)
    history_match_count = len(historical_pr_ci_rows)
    summary = {
        "window_days": 7,
        "chains": len(recent),
        "closed": sum(value in closed_statuses for value in outcomes),
        "completed": sum(value == "COMPLETED" for value in outcomes),
        "blocked": sum(value in {"BLOCKED", "FAILED"} for value in outcomes),
        "active": sum(value == "IN_PROGRESS" for value in outcomes),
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
        "hold_reason_counts": hold_reason_counts,
        "hold_reason_breakdown": hold_reason_breakdown,
        "pr_ci_counts": current_pr_ci_counts,
        "pr_ci_reason_counts": current_pr_ci_reason_counts,
        "pr_ci_evidence": {
            "denominator_chains": len(recent),
            "current_status_counts": current_pr_ci_counts,
            "historical_status_counts": historical_pr_ci_counts,
            "history_matched_summary_only_chains": history_match_count,
            "summary_only_chains": summary_only_count,
            "no_linked_pr_chains": current_pr_ci_reason_counts.get("NO_LINKED_PR", 0),
            "pr_unresolved_chains": current_pr_ci_reason_counts.get("PR_NOT_RESOLVED", 0),
            "current_reason_buckets_mutually_exclusive": True,
            "historical_counts_overlap_current_status_counts": True,
            "summary_coverage_numerator": history_match_count,
            "summary_coverage_denominator": summary_only_count,
            "summary_coverage_rate": (
                history_match_count / summary_only_count if summary_only_count else None
            ),
            "history_retained_records": len(pr_ci_history_records),
            "history_rejected_prior_records": rejected_prior_pr_ci_history,
            "history_capacity_evicted_records": (
                prior_history_evictions + history_capacity_evictions
            ),
            "history_serialized_bytes": pr_ci_history_bytes,
            "history_max_records": PR_CI_HISTORY_MAX_RECORDS,
            "history_max_serialized_bytes": PR_CI_HISTORY_MAX_BYTES,
            "history_max_input_records": PR_CI_HISTORY_MAX_INPUT_RECORDS,
            "history_ttl_days": PR_CI_HISTORY_TTL.days,
            "history_source_max_age_seconds": int(PR_CI_HISTORY_SOURCE_MAX_AGE.total_seconds()),
            "completion_rate": {
                "numerator": status_counts["COMPLETED"],
                "denominator": len(recent),
                "rate": status_counts["COMPLETED"] / len(recent) if recent else None,
            },
        },
    }
    return {
        "generated_at": current.isoformat(),
        "pr_snapshot": "STALE" if pr_stale or prs is None else "CURRENT",
        "alerts": new_alerts,
        "state": {
            "initialized": True,
            "active_alert_keys": sorted(active_keys),
            "pr_ci_history": pr_ci_history_records,
        },
        "handoff_7d": summary,
        "tasks": rows,
        "resources": resource_rows,
        "acceptance_layers": ["local_evidence", "pr_ci", "formal_data", "ui_readback"],
    }
