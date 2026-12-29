from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from tools.msa_ledger_digest import (
    PR_CI_HISTORY_MAX_BYTES,
    PR_CI_HISTORY_MAX_RECORDS,
    build_digest,
)


def _merged_ci_pr(
    number: int,
    head: str,
    observed_at: datetime,
    *,
    repository: str = "owner/repo",
    status: str = "PASS",
) -> dict[str, object]:
    check_status, conclusion = {
        "PASS": ("COMPLETED", "SUCCESS"),
        "FAIL": ("COMPLETED", "FAILURE"),
        "CANCELLED": ("COMPLETED", "CANCELLED"),
        "SKIPPED": ("COMPLETED", "SKIPPED"),
        "PENDING": ("IN_PROGRESS", None),
    }.get(status, ("COMPLETED", "SUCCESS"))
    return {
        "number": number,
        "repository": repository,
        "state": "MERGED",
        "url": f"https://github.com/{repository}/pull/{number}",
        "headRefOid": head,
        "prDetailsStatus": "DETAILED",
        "prDetailObservedAt": observed_at.isoformat(),
        "statusCheckRollup": (
            []
            if status == "MISSING"
            else [{"status": check_status, "conclusion": conclusion, "headRefOid": head}]
        ),
    }


def test_digest_baselines_alerts_and_keeps_acceptance_layers_separate() -> None:
    now = datetime(2026, 12, 23, 12, tzinfo=UTC)
    chains = [
        {
            "code": "task-a",
            "status": "BLOCKED",
            "next_step": "待 Owner",
            "last_activity": (now - timedelta(hours=1)).isoformat(),
            "collapsed_rows": 2,
            "result": "/task/result.json",
            "pr": 12,
        }
    ]
    resources = [
        {
            "code": "task-a",
            "path": "/scratch/db",
            "status": "PREVIEW_ONLY",
            "reason": "等待 Owner 授權",
        },
        {"code": "task-a", "path": "/protected", "status": "HOLD", "reason": "保留"},
    ]
    baseline = build_digest(chains, None, resources, now=now, previous={}, pr_stale=True)
    assert baseline["alerts"] == []
    assert baseline["tasks"][0]["local_evidence"] == "RECORDED"
    assert baseline["tasks"][0]["pr_ci"] == "UNKNOWN"
    assert baseline["tasks"][0]["formal_data"] == "UNKNOWN"
    assert baseline["tasks"][0]["ui_readback"] == "UNKNOWN"
    assert baseline["handoff_7d"]["collapsed_handoffs"] == 2
    assert baseline["handoff_7d"]["completed"] == 0
    assert baseline["handoff_7d"]["closed"] == 1
    assert baseline["handoff_7d"]["resource_counts"]["HOLD"] == 1
    repeated = build_digest(
        chains,
        None,
        resources,
        now=now + timedelta(minutes=1),
        previous=baseline["state"],
        pr_stale=True,
    )
    assert repeated["alerts"] == []
    assert repeated["handoff_7d"]["chains"] == 1


def test_digest_reports_only_changed_action_and_ci_failures() -> None:
    now = datetime(2026, 12, 23, 12, tzinfo=UTC)
    chains = [
        {
            "code": "task-a",
            "status": "BLOCKED",
            "next_step": "給 exact path",
            "last_activity": now.isoformat(),
            "pr": 12,
        },
        {
            "code": "task-old",
            "status": "COMPLETED",
            "last_activity": (now - timedelta(days=9)).isoformat(),
        },
    ]
    prs = [
        {
            "number": 12,
            "state": "OPEN",
            "headRefOid": "head-12",
            "reviewDecision": "APPROVED",
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "FAILURE"}],
        }
    ]
    current = build_digest(chains, prs, [], now=now, previous={"initialized": True}, pr_stale=False)
    assert len(current["alerts"]) == 2
    assert current["handoff_7d"]["chains"] == 1
    assert current["tasks"][0]["pr_ci"] == "FAIL"
    assert current["tasks"][0]["pr_ci_reason"] == "CHECK_FAILURE"
    assert current["handoff_7d"]["pr_ci_counts"] == {"FAIL": 1}
    assert current["handoff_7d"]["pr_ci_reason_counts"] == {"CHECK_FAILURE": 1}
    repeated = build_digest(
        chains, prs, [], now=now + timedelta(minutes=5), previous=current["state"], pr_stale=False
    )
    assert repeated["alerts"] == []
    changed = build_digest(
        [dict(chains[0], next_step="Owner 已補 path"), chains[1]],
        prs,
        [],
        now=now + timedelta(minutes=6),
        previous=current["state"],
        pr_stale=False,
    )
    assert len(changed["alerts"]) == 1


def test_pr_staleness_does_not_create_ci_alert_and_unknown_resource_is_held() -> None:
    now = datetime(2026, 12, 23, 12, tzinfo=UTC)
    digest = build_digest(
        [{"code": "task-a", "status": "IN_PROGRESS", "pr": 7}],
        [{"number": 7, "state": "OPEN", "statusCheckRollup": []}],
        [{"code": "task-a", "path": "/x", "status": "DELETE_NOW", "reason": "bad"}],
        now=now,
        previous={"initialized": True},
        pr_stale=True,
    )
    assert digest["alerts"] == []
    assert digest["tasks"][0]["pr_ci"] == "UNKNOWN"
    assert digest["resources"][0]["status"] == "HOLD"


def test_hold_reason_counts_reconcile_without_changing_resource_eligibility() -> None:
    now = datetime(2026, 12, 26, 12, tzinfo=UTC)
    resources = [
        {
            "code": "a",
            "path": "/a",
            "status": "HOLD",
            "reason": "重複路徑",
            "reason_code": "DUPLICATE_INVENTORY_PATH",
            "required_release_evidence": ["來源盤點列", "去重對帳"],
        },
        {
            "code": "b",
            "path": "/b",
            "status": "HOLD",
            "reason": "重複路徑",
            "reason_code": "DUPLICATE_INVENTORY_PATH",
            "required_release_evidence": ["來源盤點列", "去重對帳"],
        },
        {"code": "c", "path": "/c", "status": "HOLD", "reason": "  "},
        {"code": "d", "path": "/d", "status": "UNKNOWN", "reason": "狀態未分類"},
        {"code": "e", "path": "/e", "status": "SAVE_FIRST", "reason": "需先保存"},
        {"code": "f", "path": "/f", "status": "PREVIEW_ONLY", "reason": "待確認"},
    ]

    digest = build_digest([], None, resources, now=now, previous={}, pr_stale=True)
    summary = digest["handoff_7d"]

    assert summary["hold_reason_counts"] == {"原因未知": 1, "狀態未分類": 1, "重複路徑": 2}
    assert sum(summary["hold_reason_counts"].values()) == summary["resource_counts"]["HOLD"] == 4
    assert summary["hold_reason_breakdown"] == {
        "denominator": 4,
        "unclassified_count": 2,
        "by_reason_code": {
            "DUPLICATE_INVENTORY_PATH": {
                "count": 2,
                "ratio": 0.5,
                "required_release_evidence": ["來源盤點列", "去重對帳"],
            },
            "UNCLASSIFIED_HOLD_REASON": {
                "count": 2,
                "ratio": 0.5,
                "required_release_evidence": ["原始盤點列、精確路徑、任務身份與可追溯的解鎖證據"],
            },
        },
    }
    assert (
        sum(item["count"] for item in summary["hold_reason_breakdown"]["by_reason_code"].values())
        == summary["hold_reason_breakdown"]["denominator"]
    )
    assert digest["resources"][0]["reason_code"] == "DUPLICATE_INVENTORY_PATH"
    assert digest["resources"][0]["required_release_evidence"] == ["來源盤點列", "去重對帳"]
    assert [resource["status"] for resource in digest["resources"]] == [
        "HOLD",
        "HOLD",
        "HOLD",
        "HOLD",
        "SAVE_FIRST",
        "PREVIEW_ONLY",
    ]
    assert summary["resource_counts"] == {
        "CODE_REVIEW": 0,
        "HOLD": 4,
        "PREVIEW_ONLY": 1,
        "SAVE_FIRST": 1,
    }


def test_digest_preserves_prior_pr_alert_keys_while_pr_snapshot_is_stale() -> None:
    now = datetime(2026, 12, 23, 12, tzinfo=UTC)
    previous = {
        "initialized": True,
        "active_alert_keys": ["pr:7:ci-failed", "task:old:BLOCKED:wait"],
    }
    digest = build_digest([], None, [], now=now, previous=previous, pr_stale=True)
    assert digest["alerts"] == []
    assert digest["state"]["active_alert_keys"] == ["pr:7:ci-failed"]


def test_ambiguous_branch_and_skipped_checks_are_not_success() -> None:
    digest = build_digest(
        [{"code": "foo", "branch": "topic"}, {"code": "bar", "pr": 2}],
        [
            {"number": 1, "headRefName": "topic"},
            {
                "number": 2,
                "headRefName": "topic",
                "headRefOid": "head-2",
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SKIPPED"}],
            },
        ],
        [],
        now=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
        previous={"initialized": True},
        pr_stale=False,
    )
    assert digest["tasks"][0]["pr"] is None
    assert digest["tasks"][1]["pr_ci"] == "SKIPPED"
    assert digest["alerts"] == []


def test_handoff_summary_has_exclusive_statuses_and_explicit_completion_rate() -> None:
    now = datetime(2026, 12, 24, 12, tzinfo=UTC)
    states = [
        ("COMPLETED", "agent", "done"),
        ("PARTIAL", "agent", "finish evidence"),
        ("BLOCKED", "owner", "provide authorization"),
        ("BLOCKED", "", ""),
        ("FAILED", "agent", "fix test"),
        ("進行中", "agent", "continue"),
        ("歷史未確認", "", "review history"),
        ("已結案", "", "closed"),
        ("已釋放", "", "released"),
        ("查不到", "", "locate receipt"),
        ("NEW_STATE", "", "classify"),
    ]
    chains = [
        {
            "code": f"task-{index}",
            "status": status,
            "next_by": owner,
            "next_step": next_step,
            "last_activity": now.isoformat(),
        }
        for index, (status, owner, next_step) in enumerate(states)
    ]

    summary = build_digest(chains, None, [], now=now, previous={}, pr_stale=True)["handoff_7d"]

    assert summary["chains"] == 11
    assert sum(summary["status_counts"].values()) == 11
    assert summary["status_counts"] == {
        "COMPLETED": 1,
        "PARTIAL": 1,
        "BLOCKED": 2,
        "FAILED": 1,
        "IN_PROGRESS": 1,
        "HISTORICAL_UNCONFIRMED": 1,
        "CLOSED": 1,
        "RELEASED": 1,
        "UNAVAILABLE": 1,
        "OTHER_OR_UNKNOWN": 1,
    }
    assert summary["completion_rate"] == {
        "numerator": 1,
        "denominator": 11,
        "rate": 1 / 11,
    }
    assert summary["blocker_ownership"] == {
        "BLOCKED": {"owner": 1, "agent": 0, "unassigned": 1},
        "FAILED": {"owner": 0, "agent": 1, "unassigned": 0},
    }
    assert summary["blockers_missing_next_step"] == 1


def test_empty_handoff_window_has_no_invented_completion_percentage() -> None:
    summary = build_digest(
        [], None, [], now=datetime(2026, 12, 24, 12, tzinfo=UTC), previous={}, pr_stale=True
    )["handoff_7d"]

    assert summary["completion_rate"] == {"numerator": 0, "denominator": 0, "rate": None}
    assert summary["status_counts"]["OTHER_OR_UNKNOWN"] == 0


def test_delivery_and_guard_closure_states_remain_separate() -> None:
    now = datetime(2026, 12, 25, 12, tzinfo=UTC)
    chains = [
        {"code": "merged-not-closed", "status": "進行中", "pr": 1080},
        {"code": "historical-blocked", "status": "BLOCKED", "pr": 943},
        {"code": "superseded-candidate", "status": "COMPLETED", "pr": 1047},
        {"code": "unlinked", "status": "進行中"},
    ]
    prs = [
        {
            "number": 1080,
            "state": "MERGED",
            "headRefOid": "head-a",
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        },
        {
            "number": 943,
            "state": "MERGED",
            "headRefOid": "head-b",
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        },
        {"number": 1047, "state": "CLOSED", "headRefOid": "head-c"},
    ]
    digest = build_digest(chains, prs, [], now=now, previous={}, pr_stale=False)
    by_code = {row["code"]: row for row in digest["tasks"]}

    assert by_code["merged-not-closed"]["task_status"] == "進行中"
    assert by_code["merged-not-closed"]["closure_status"] == "OPEN"
    assert by_code["merged-not-closed"]["delivery_status"] == "MERGED"
    assert by_code["merged-not-closed"]["original_pr"] == 1080
    assert by_code["merged-not-closed"]["effective_pr"] == 1080
    assert by_code["historical-blocked"]["task_status"] == "BLOCKED"
    assert by_code["historical-blocked"]["closure_status"] == "BLOCKED"
    assert by_code["historical-blocked"]["delivery_status"] == "MERGED"
    assert by_code["superseded-candidate"]["delivery_status"] == "CLOSED_UNMERGED"
    assert by_code["superseded-candidate"]["replacement_pr"] is None
    assert by_code["superseded-candidate"]["replacement_status"] == "UNKNOWN"
    assert by_code["unlinked"]["delivery_status"] == "NOT_LINKED"
    assert by_code["historical-blocked"]["pr_ci"] == "PASS"
    assert by_code["historical-blocked"]["pr_ci_head_oid"] == "head-b"


def test_stale_pr_snapshot_does_not_claim_delivery_or_replacement() -> None:
    now = datetime(2026, 12, 25, 12, tzinfo=UTC)
    row = build_digest(
        [{"code": "task-a", "status": "進行中", "pr": 1047}],
        [{"number": 1047, "state": "CLOSED"}],
        [],
        now=now,
        previous={},
        pr_stale=True,
    )["tasks"][0]
    assert row["delivery_status"] == "UNKNOWN"
    assert row["effective_pr"] is None
    assert row["replacement_status"] == "UNKNOWN"


def test_verified_replacement_updates_delivery_but_preserves_original_task_state() -> None:
    now = datetime(2026, 12, 25, 12, tzinfo=UTC)
    prs = [
        {
            "number": 1047,
            "state": "CLOSED",
            "url": "https://github.com/kelvinhuang0327/MathStatisticalAnalysis/pull/1047",
            "body": "Superseded by #1053",
            "headRefOid": "old-head",
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        },
        {
            "number": 1053,
            "state": "MERGED",
            "url": "https://github.com/kelvinhuang0327/MathStatisticalAnalysis/pull/1053",
            "body": "Supersedes #1047",
            "headRefOid": "final-head",
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        },
    ]
    row = build_digest(
        [
            {
                "code": "ldx2",
                "status": "BLOCKED",
                "next_by": "owner",
                "next_step": "等待 CI 通過後核對剩餘驗收",
                "pr": 1047,
            }
        ],
        prs,
        [],
        now=now,
        previous={},
        pr_stale=False,
    )["tasks"][0]

    assert row["task_status"] == "BLOCKED"
    assert row["closure_status"] == "BLOCKED"
    assert row["original_pr"] == 1047
    assert row["effective_pr"] == 1053
    assert row["replacement_pr"] == 1053
    assert row["replacement_status"] == "VERIFIED"
    assert row["pr_state"] == "CLOSED"
    assert row["effective_pr_state"] == "MERGED"
    assert row["delivery_status"] == "MERGED"
    assert row["pr_ci"] == "PASS"
    assert row["pr_ci_head_oid"] == "final-head"
    assert row["delivery_hint"] == "交付證據已更新，待原線核對剩餘驗收"  # noqa: RUF001


def test_merged_pr_number_is_used_only_when_unique_and_consistent() -> None:
    now = datetime(2026, 12, 25, 12, tzinfo=UTC)
    prs = [
        {
            "number": 983,
            "state": "MERGED",
            "headRefOid": "head-983",
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        },
        {"number": 943, "state": "MERGED", "headRefOid": "head-943"},
    ]
    digest = build_digest(
        [
            {"code": "clr2", "status": "進行中", "merged_pr_number": 983},
            {
                "code": "conflict",
                "status": "BLOCKED",
                "pr": 943,
                "merged_pr_number": 983,
            },
        ],
        prs,
        [],
        now=now,
        previous={},
        pr_stale=False,
    )
    by_code = {row["code"]: row for row in digest["tasks"]}

    assert by_code["clr2"]["original_pr"] is None
    assert by_code["clr2"]["effective_pr"] == 983
    assert by_code["clr2"]["delivery_status"] == "MERGED"
    assert by_code["clr2"]["pr_ci"] == "PASS"
    assert by_code["conflict"]["original_pr"] == 943
    assert by_code["conflict"]["effective_pr"] is None
    assert by_code["conflict"]["replacement_status"] == "UNKNOWN"
    assert by_code["conflict"]["delivery_status"] == "UNKNOWN"


def test_replacement_requires_reciprocal_unique_same_repo_non_stale_evidence() -> None:
    now = datetime(2026, 12, 25, 12, tzinfo=UTC)
    repository = "https://github.com/kelvinhuang0327/MathStatisticalAnalysis/pull/"

    def replacement_status(
        prs: list[dict[str, object]], *, stale: bool = False
    ) -> dict[str, object]:
        return build_digest(
            [{"code": "old", "status": "COMPLETED", "pr": 1047}],
            prs,
            [],
            now=now,
            previous={},
            pr_stale=stale,
        )["tasks"][0]

    old: dict[str, object] = {
        "number": 1047,
        "state": "CLOSED",
        "url": repository + "1047",
        "body": "Superseded by #1053",
    }
    successor: dict[str, object] = {
        "number": 1053,
        "state": "MERGED",
        "url": repository + "1053",
        "body": "Supersedes #1047",
    }

    one_way = replacement_status([old, dict(successor, body="No reciprocal link")])
    assert one_way["replacement_status"] == "UNKNOWN"
    assert one_way["effective_pr"] == 1047

    duplicate = replacement_status([old, successor, dict(successor)])
    assert duplicate["replacement_status"] == "UNKNOWN"
    assert duplicate["effective_pr"] == 1047

    cross_repo = replacement_status([dict(old, body="Superseded by other/repo#1053"), successor])
    assert cross_repo["replacement_status"] == "UNKNOWN"

    cycle = replacement_status([old, dict(successor, body="Supersedes #1047; Superseded by #1047")])
    assert cycle["replacement_status"] == "UNKNOWN"

    multiple_backlinks = replacement_status(
        [old, dict(successor, body="Supersedes #1047; Supersedes #9999")]
    )
    assert multiple_backlinks["replacement_status"] == "UNKNOWN"

    stale = replacement_status([old, successor], stale=True)
    assert stale["replacement_status"] == "UNKNOWN"
    assert stale["effective_pr"] is None


def test_merged_ci_history_is_shown_as_historical_not_current_on_summary_only() -> None:
    now = datetime(2026, 12, 29, 16, 0, tzinfo=UTC)
    observed = now - timedelta(minutes=8)
    head = "a" * 40
    chain = {
        "code": "merged-task",
        "status": "COMPLETED",
        "pr": 1245,
        "last_activity": now.isoformat(),
    }
    detailed = _merged_ci_pr(1245, head, observed)
    first = build_digest([chain], [detailed], [], now=now, previous={}, pr_stale=False)
    assert first["tasks"][0]["pr_ci"] == "PASS"
    assert first["state"]["pr_ci_history"][0]["observed_at"] == "2026-12-29T15:52:00Z"

    summary = dict(detailed, prDetailsStatus="SUMMARY")
    summary.pop("statusCheckRollup")
    summary.pop("prDetailObservedAt")
    second_now = now + timedelta(minutes=5)
    second = build_digest(
        [chain], [summary], [], now=second_now, previous=first["state"], pr_stale=False
    )
    row = second["tasks"][0]
    evidence = second["handoff_7d"]["pr_ci_evidence"]
    assert row["pr_ci"] == "UNKNOWN"
    assert row["pr_ci_reason"] == "SUMMARY_ONLY"
    assert row["historical_pr_ci"]["status"] == "PASS"
    assert row["historical_pr_ci"]["head_oid"] == head
    assert row["historical_pr_ci"]["observed_at"] == "2026-12-29T15:52:00Z"
    assert evidence["current_status_counts"] == {"UNKNOWN": 1}
    assert evidence["historical_status_counts"] == {"PASS": 1}
    assert evidence["summary_only_chains"] == 1
    assert evidence["history_matched_summary_only_chains"] == 1
    assert evidence["summary_coverage_numerator"] == 1
    assert evidence["summary_coverage_denominator"] == 1
    assert second["handoff_7d"]["completion_rate"] == first["handoff_7d"]["completion_rate"]


def test_merged_ci_history_does_not_cross_repo_pr_head_or_replacement_identity() -> None:
    now = datetime(2026, 12, 29, 16, 0, tzinfo=UTC)
    history = build_digest(
        [{"code": "old", "status": "COMPLETED", "pr": 1047}],
        [_merged_ci_pr(1047, "a" * 40, now - timedelta(minutes=5))],
        [],
        now=now,
        previous={},
        pr_stale=False,
    )["state"]

    mismatches: list[tuple[int, str, str, dict[str, object]]] = [
        (1047, "owner/repo", "b" * 40, {}),
        (1047, "other/repo", "a" * 40, {}),
        (1048, "owner/repo", "a" * 40, {}),
        (1047, "owner/repo", "short", {}),
        (1047, "owner/repo", "a" * 40, {"checksHeadOid": "b" * 40}),
    ]
    for pr_number, repository, head, extra in mismatches:
        summary = {
            "number": pr_number,
            "repository": repository,
            "state": "MERGED",
            "headRefOid": head,
            "prDetailsStatus": "SUMMARY",
            **extra,
        }
        row = build_digest(
            [{"code": "same", "status": "COMPLETED", "pr": pr_number}],
            [summary],
            [],
            now=now + timedelta(minutes=1),
            previous=history,
            pr_stale=False,
        )["tasks"][0]
        assert row["pr_ci"] == "UNKNOWN"
        assert row["historical_pr_ci"] is None

    ambiguous = _merged_ci_pr(1047, "a" * 40, now, status="PASS")
    duplicate = dict(ambiguous, headRefOid="b" * 40)
    ambiguous_row = build_digest(
        [{"code": "ambiguous", "status": "COMPLETED", "pr": 1047}],
        [ambiguous, duplicate],
        [],
        now=now,
        previous=history,
        pr_stale=False,
    )["tasks"][0]
    assert ambiguous_row["pr_ci"] == "UNKNOWN"
    assert ambiguous_row["historical_pr_ci"] is None

    old = {
        "number": 1047,
        "repository": "owner/repo",
        "url": "https://github.com/owner/repo/pull/1047",
        "state": "CLOSED",
        "body": "Superseded by #1053",
    }
    successor = {
        "number": 1053,
        "repository": "owner/repo",
        "url": "https://github.com/owner/repo/pull/1053",
        "state": "MERGED",
        "headRefOid": "c" * 40,
        "prDetailsStatus": "SUMMARY",
        "body": "Supersedes #1047",
    }
    replacement_row = build_digest(
        [{"code": "replacement", "status": "COMPLETED", "pr": 1047}],
        [old, successor],
        [],
        now=now + timedelta(minutes=1),
        previous=history,
        pr_stale=False,
    )["tasks"][0]
    assert replacement_row["effective_pr"] == 1053
    assert replacement_row["pr_ci_reason"] == "SUMMARY_ONLY"
    assert replacement_row["historical_pr_ci"] is None


def test_same_head_new_failure_replaces_prior_pass_and_terminal_states_stay_distinct() -> None:
    now = datetime(2026, 12, 29, 16, 0, tzinfo=UTC)
    head = "d" * 40
    chain = {"code": "merged", "status": "COMPLETED", "pr": 1249}
    first = build_digest(
        [chain],
        [_merged_ci_pr(1249, head, now - timedelta(minutes=10), status="PASS")],
        [],
        now=now,
        previous={},
        pr_stale=False,
    )
    failure = build_digest(
        [chain],
        [_merged_ci_pr(1249, head, now - timedelta(minutes=1), status="FAIL")],
        [],
        now=now,
        previous=first["state"],
        pr_stale=False,
    )
    assert failure["tasks"][0]["pr_ci"] == "FAIL"
    assert failure["tasks"][0]["pr_ci_reason"] == "CHECK_FAILURE"
    assert failure["tasks"][0]["historical_pr_ci"] is None
    assert failure["state"]["pr_ci_history"][0]["status"] == "FAIL"

    summary = dict(_merged_ci_pr(1249, head, now, status="PASS"), prDetailsStatus="SUMMARY")
    summary.pop("statusCheckRollup")
    summary.pop("prDetailObservedAt")
    later = build_digest(
        [chain],
        [summary],
        [],
        now=now + timedelta(minutes=2),
        previous=failure["state"],
        pr_stale=False,
    )
    assert later["tasks"][0]["pr_ci"] == "UNKNOWN"
    assert later["tasks"][0]["historical_pr_ci"]["status"] == "FAIL"

    expected = {
        "CANCELLED": "CANCELLED",
        "SKIPPED": "SKIPPED",
        "PENDING": "PENDING",
        "MISSING": "MISSING",
    }
    for source_status, expected_status in expected.items():
        result = build_digest(
            [{"code": source_status, "status": "COMPLETED", "pr": 1252}],
            [_merged_ci_pr(1252, head, now, status=source_status)],
            [],
            now=now,
            previous={},
            pr_stale=False,
        )
        assert result["tasks"][0]["pr_ci"] == expected_status
        assert result["state"]["pr_ci_history"][0]["status"] == expected_status


def test_pr_ci_history_compatibility_expiry_corruption_and_recomputable_counts() -> None:
    now = datetime(2026, 12, 29, 16, 0, tzinfo=UTC)
    expired: dict[str, object] = {
        "repository": "owner/repo",
        "pr_number": 1,
        "head_oid": "a" * 40,
        "status": "PASS",
        "reason": "CHECKS_SUCCESS",
        "observed_at": (now - timedelta(days=366)).isoformat(),
        "source": "DETAILED_MERGED_PR",
    }
    malformed = dict(expired, pr_number=2, head_oid="short", observed_at=now.isoformat())
    future = dict(expired, pr_number=3, observed_at=(now + timedelta(minutes=1)).isoformat())
    conflicting_pass = dict(expired, pr_number=4, observed_at=now.isoformat())
    conflicting_fail = dict(
        conflicting_pass,
        status="FAIL",
        reason="CHECK_FAILURE",
    )
    previous: dict[str, Any] = {
        "initialized": True,
        "active_alert_keys": ["pr:1:ci-failed"],
        "pr_ci_history": [expired, malformed, future, conflicting_pass, conflicting_fail],
    }
    result = build_digest([], None, [], now=now, previous=previous, pr_stale=True)
    evidence = result["handoff_7d"]["pr_ci_evidence"]
    assert result["state"]["active_alert_keys"] == ["pr:1:ci-failed"]
    assert result["state"]["pr_ci_history"] == []
    assert evidence["history_retained_records"] == 0
    assert evidence["history_rejected_prior_records"] == 5
    assert evidence["summary_coverage_numerator"] == 0
    assert evidence["summary_coverage_denominator"] == 0
    assert evidence["summary_coverage_rate"] is None
    assert result["handoff_7d"]["completion_rate"] == {
        "numerator": 0,
        "denominator": 0,
        "rate": None,
    }

    legacy_state: dict[str, Any] = {"initialized": True, "active_alert_keys": []}
    legacy = build_digest([], None, [], now=now, previous=legacy_state, pr_stale=True)
    assert legacy["state"]["pr_ci_history"] == []
    corrupt_state = dict(legacy_state, pr_ci_history="not-a-list")
    corrupt = build_digest([], None, [], now=now, previous=corrupt_state, pr_stale=True)
    assert corrupt["state"]["pr_ci_history"] == []
    assert corrupt["handoff_7d"]["pr_ci_evidence"]["history_rejected_prior_records"] == 1


def test_pr_ci_history_has_deterministic_record_and_byte_bounds() -> None:
    now = datetime(2026, 12, 29, 16, 0, tzinfo=UTC)
    records: list[dict[str, object]] = []
    for index in range(PR_CI_HISTORY_MAX_RECORDS):
        repository = f"{'o' * 39}/{'r' * 96}{index:04d}"
        records.append(
            {
                "repository": repository,
                "pr_number": index + 1,
                "head_oid": f"{index:040x}",
                "status": "PASS",
                "reason": "CHECKS_SUCCESS",
                "observed_at": (now - timedelta(seconds=index)).isoformat(),
                "source": "DETAILED_MERGED_PR",
            }
        )
    previous: dict[str, Any] = {
        "initialized": True,
        "active_alert_keys": [],
        "pr_ci_history": records,
    }
    first = build_digest([], None, [], now=now, previous=previous, pr_stale=False)
    second = build_digest([], None, [], now=now, previous=previous, pr_stale=False)
    state_records = first["state"]["pr_ci_history"]
    serialized = json.dumps(
        state_records, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    evidence = first["handoff_7d"]["pr_ci_evidence"]
    assert first["state"] == second["state"]
    assert evidence == second["handoff_7d"]["pr_ci_evidence"]
    assert len(state_records) <= PR_CI_HISTORY_MAX_RECORDS
    assert len(serialized.encode("utf-8")) <= PR_CI_HISTORY_MAX_BYTES
    assert evidence["history_retained_records"] == len(state_records)
    assert evidence["history_capacity_evicted_records"] == len(records) - len(state_records)
    assert evidence["history_capacity_evicted_records"] > 0


def test_ci_states_are_distinct_and_bound_to_the_current_head() -> None:
    now = datetime(2026, 12, 25, 12, tzinfo=UTC)
    cases: list[tuple[str, list[dict[str, object]], str, str | None]] = [
        ("missing", [], "MISSING", "current-head"),
        (
            "cancelled",
            [{"status": "COMPLETED", "conclusion": "CANCELLED"}],
            "CANCELLED",
            "current-head",
        ),
        (
            "skipped",
            [{"status": "COMPLETED", "conclusion": "SKIPPED"}],
            "SKIPPED",
            "current-head",
        ),
        (
            "failed",
            [{"status": "COMPLETED", "conclusion": "FAILURE"}],
            "FAIL",
            "current-head",
        ),
        (
            "pending",
            [{"status": "IN_PROGRESS", "conclusion": None}],
            "PENDING",
            "current-head",
        ),
        (
            "passed",
            [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            "PASS",
            "current-head",
        ),
        (
            "summary-only",
            [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            "UNKNOWN",
            "current-head",
        ),
        (
            "old-head",
            [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            "UNKNOWN",
            None,
        ),
    ]
    for code, checks, expected, expected_head in cases:
        pr: dict[str, object] = {
            "number": 17,
            "state": "OPEN",
            "headRefOid": "current-head",
            "statusCheckRollup": checks,
        }
        if code == "summary-only":
            pr["prDetailsStatus"] = "SUMMARY"
        if code == "old-head":
            pr["checksHeadOid"] = "old-head"
        row = build_digest(
            [{"code": code, "status": "進行中", "pr": 17}],
            [pr],
            [],
            now=now,
            previous={},
            pr_stale=False,
        )["tasks"][0]
        assert row["pr_ci"] == expected
        assert row["pr_ci_head_oid"] == expected_head


def test_ci_reason_distinguishes_missing_stale_and_malformed_evidence() -> None:
    now = datetime(2026, 12, 25, 12, tzinfo=UTC)
    chains = [
        {"code": "unlinked", "status": "IN_PROGRESS"},
        {"code": "summary", "status": "IN_PROGRESS", "pr": 1},
        {"code": "no-checks", "status": "IN_PROGRESS", "pr": 2},
        {"code": "no-head", "status": "IN_PROGRESS", "pr": 3},
        {"code": "bad-check", "status": "IN_PROGRESS", "pr": 4},
        {"code": "head-mismatch", "status": "IN_PROGRESS", "pr": 5},
        {"code": "stale", "status": "IN_PROGRESS", "pr": 6},
    ]
    prs: list[dict[str, object]] = [
        {"number": 1, "state": "MERGED", "prDetailsStatus": "SUMMARY"},
        {
            "number": 2,
            "state": "MERGED",
            "headRefOid": "head-2",
            "statusCheckRollup": [],
        },
        {"number": 3, "state": "MERGED", "statusCheckRollup": []},
        {
            "number": 4,
            "state": "MERGED",
            "headRefOid": "head-4",
            "statusCheckRollup": [None],
        },
        {
            "number": 5,
            "state": "MERGED",
            "headRefOid": "head-5",
            "statusCheckRollup": [
                {"status": "COMPLETED", "conclusion": "SUCCESS", "headRefOid": "old"}
            ],
        },
        {
            "number": 6,
            "state": "MERGED",
            "headRefOid": "head-6",
            "statusCheckRollup": [
                {"status": "COMPLETED", "conclusion": "SUCCESS", "headRefOid": "head-6"}
            ],
        },
    ]
    digest = build_digest(
        chains,
        prs,
        [],
        now=now,
        previous={},
        pr_stale=False,
    )
    by_code = {row["code"]: row for row in digest["tasks"]}
    assert by_code["unlinked"]["pr_ci_reason"] == "NO_LINKED_PR"
    assert by_code["summary"]["pr_ci_reason"] == "SUMMARY_ONLY"
    assert by_code["no-checks"]["pr_ci_reason"] == "NO_CHECKS"
    assert by_code["no-head"]["pr_ci_reason"] == "HEAD_MISSING"
    assert by_code["bad-check"]["pr_ci_reason"] == "MALFORMED_EVIDENCE"
    assert by_code["head-mismatch"]["pr_ci_reason"] == "HEAD_MISMATCH"

    stale = build_digest(
        [chains[-1]],
        prs[-1:],
        [],
        now=now,
        previous={},
        pr_stale=True,
    )["tasks"][0]
    assert stale["pr_ci"] == "UNKNOWN"
    assert stale["pr_ci_reason"] == "STALE_EVIDENCE"


def test_ci_malformed_or_conflicting_fields_never_pass_or_crash() -> None:
    now = datetime(2026, 12, 25, 12, tzinfo=UTC)
    cases: list[tuple[str, dict[str, object], str]] = [
        (
            "unhashable-conclusion",
            {
                "statusCheckRollup": [
                    {"status": "COMPLETED", "conclusion": {"unexpected": "object"}}
                ]
            },
            "MALFORMED_EVIDENCE",
        ),
        (
            "conflicting-check-head-aliases",
            {
                "statusCheckRollup": [
                    {
                        "status": "COMPLETED",
                        "conclusion": "SUCCESS",
                        "headRefOid": "current-head",
                        "headSha": "different-head",
                    }
                ]
            },
            "HEAD_MISMATCH",
        ),
        (
            "malformed-check-head",
            {
                "statusCheckRollup": [
                    {
                        "status": "COMPLETED",
                        "conclusion": "SUCCESS",
                        "headRefOid": {"unexpected": "object"},
                    }
                ]
            },
            "MALFORMED_EVIDENCE",
        ),
        (
            "malformed-check-status",
            {"statusCheckRollup": [{"status": ["COMPLETED"], "conclusion": "SUCCESS"}]},
            "MALFORMED_EVIDENCE",
        ),
        (
            "malformed-rollup-object",
            {"statusCheckRollup": {"state": "SUCCESS"}},
            "MALFORMED_EVIDENCE",
        ),
    ]
    for code, details, reason in cases:
        row = build_digest(
            [{"code": code, "status": "IN_PROGRESS", "pr": 21}],
            [
                {
                    "number": 21,
                    "state": "OPEN",
                    "headRefOid": "current-head",
                    **details,
                }
            ],
            [],
            now=now,
            previous={},
            pr_stale=False,
        )["tasks"][0]
        assert row["pr_ci"] == "UNKNOWN"
        assert row["pr_ci_reason"] == reason

    malformed_summary_head = build_digest(
        [{"code": "bad-summary-head", "status": "IN_PROGRESS", "pr": 22}],
        [
            {
                "number": 22,
                "state": "OPEN",
                "headRefOid": "current-head",
                "checksHeadOid": {"unexpected": "object"},
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            }
        ],
        [],
        now=now,
        previous={},
        pr_stale=False,
    )["tasks"][0]
    assert malformed_summary_head["pr_ci"] == "UNKNOWN"
    assert malformed_summary_head["pr_ci_reason"] == "MALFORMED_EVIDENCE"

    empty_rollup = build_digest(
        [{"code": "empty", "status": "IN_PROGRESS", "pr": 23}],
        [
            {
                "number": 23,
                "state": "OPEN",
                "headRefOid": "current-head",
                "statusCheckRollup": [],
            }
        ],
        [],
        now=now,
        previous={},
        pr_stale=False,
    )["tasks"][0]
    assert empty_rollup["pr_ci"] == "MISSING"
    assert empty_rollup["pr_ci_reason"] == "NO_CHECKS"


def test_ci_head_mismatch_wins_over_matching_primary_head() -> None:
    now = datetime(2026, 12, 25, 12, tzinfo=UTC)
    row = build_digest(
        [{"code": "head-alias", "status": "IN_PROGRESS", "pr": 24}],
        [
            {
                "number": 24,
                "state": "OPEN",
                "headRefOid": "current-head",
                "checksHeadOid": "previous-head",
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            }
        ],
        [],
        now=now,
        previous={},
        pr_stale=False,
    )["tasks"][0]
    assert row["pr_ci"] == "UNKNOWN"
    assert row["pr_ci_reason"] == "HEAD_MISMATCH"


def test_failure_is_not_hidden_by_pending_cancelled_or_skipped_checks() -> None:
    now = datetime(2026, 12, 25, 12, tzinfo=UTC)
    checks = [
        {"status": "IN_PROGRESS", "conclusion": None},
        {"status": "COMPLETED", "conclusion": "CANCELLED"},
        {"status": "COMPLETED", "conclusion": "SKIPPED"},
        {"status": "COMPLETED", "conclusion": "FAILURE"},
    ]
    digest = build_digest(
        [{"code": "mixed", "status": "IN_PROGRESS", "pr": 20}],
        [{"number": 20, "state": "OPEN", "headRefOid": "head-20", "statusCheckRollup": checks}],
        [],
        now=now,
        previous={},
        pr_stale=False,
    )
    assert digest["tasks"][0]["pr_ci"] == "FAIL"
    assert digest["tasks"][0]["pr_ci_reason"] == "CHECK_FAILURE"


def test_duplicate_pr_numbers_and_three_way_branch_collisions_stay_unknown() -> None:
    now = datetime(2026, 12, 25, 12, tzinfo=UTC)
    prs = [
        {"number": 77, "state": "MERGED", "headRefName": "shared", "headRefOid": "a"},
        {"number": 77, "state": "MERGED", "headRefName": "shared", "headRefOid": "b"},
        {"number": 78, "state": "MERGED", "headRefName": "shared", "headRefOid": "c"},
    ]
    digest = build_digest(
        [
            {"code": "number", "status": "COMPLETED", "pr": 77},
            {"code": "branch", "status": "COMPLETED", "branch": "shared"},
        ],
        prs,
        [],
        now=now,
        previous={},
        pr_stale=False,
    )
    by_code = {row["code"]: row for row in digest["tasks"]}
    assert by_code["number"]["delivery_status"] == "UNKNOWN"
    assert by_code["number"]["pr_ci"] == "UNKNOWN"
    assert by_code["branch"]["delivery_status"] == "UNKNOWN"
    assert by_code["branch"]["pr"] is None
