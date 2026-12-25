from __future__ import annotations

from datetime import UTC, datetime, timedelta

from tools.msa_ledger_digest import build_digest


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
            "reviewDecision": "APPROVED",
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "FAILURE"}],
        }
    ]
    current = build_digest(chains, prs, [], now=now, previous={"initialized": True}, pr_stale=False)
    assert len(current["alerts"]) == 2
    assert current["handoff_7d"]["chains"] == 1
    assert current["tasks"][0]["pr_ci"] == "FAIL"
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
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SKIPPED"}],
            },
        ],
        [],
        now=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
        previous={"initialized": True},
        pr_stale=False,
    )
    assert digest["tasks"][0]["pr"] is None
    assert digest["tasks"][1]["pr_ci"] == "UNKNOWN"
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
        {"number": 1080, "state": "MERGED", "headRefOid": "head-a"},
        {"number": 943, "state": "MERGED", "headRefOid": "head-b"},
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
