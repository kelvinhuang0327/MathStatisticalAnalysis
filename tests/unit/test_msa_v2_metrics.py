"""Synthetic tests for read-only MSA v2 demand metrics."""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

from tools import msa_v2_metrics


def _write_demand(
    scratch: Path,
    day: str,
    code: str,
    *,
    branch: str | None,
    pr: int | None = None,
    continued_from: str | None = None,
    include_continuation_field: bool = True,
    omit_fields: tuple[str, ...] = (),
) -> Path:
    entry = scratch / f"run-guard-{day}" / code
    entry.mkdir(parents=True)
    owner: dict[str, object] = {
        "code": code,
        "created_at": f"{day[:4]}-{day[4:6]}-{day[6:]}T12:00:00+08:00",
        "branch": branch,
        "pr": pr,
    }
    if include_continuation_field:
        owner["continued_from"] = continued_from
    for field in omit_fields:
        owner.pop(field, None)
    (entry / "owner.json").write_text(json.dumps(owner), encoding="utf-8")
    return entry


def _pull_request(
    number: int,
    branch: str,
    *,
    merged_at: str | None = None,
    closed_at: str | None = None,
    reviews: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "number": number,
        "headRefName": branch,
        "mergedAt": merged_at,
        "closedAt": closed_at,
        "reviews": reviews or [],
    }


def _section(report: dict[str, object], name: str) -> dict[str, object]:
    return cast(dict[str, object], report[name])


def test_cross_day_continuation_is_one_demand_and_counts_owner_actions(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / "scratch"
    root = _write_demand(
        scratch,
        "20261209",
        "demand-a",
        branch="codex/feature-a",
    )
    _write_demand(
        scratch,
        "20261210",
        "demand-b",
        branch=None,
        continued_from="demand-a",
    )
    changelog = tmp_path / "MERGE_CHANGELOG.jsonl"
    changelog.write_text(
        json.dumps(
            {
                "authorization": "interactive terminal confirmation",
                "task_id": "demand-a",
                "time_utc": "2026-12-10T04:00:00Z",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    # An auxiliary goal key carries a duplicate owner record and is not a demand.
    helper = scratch / "run-guard-20261209" / "goal-example"
    helper.mkdir()
    (helper / "owner.json").write_text(
        (root / "owner.json").read_text(encoding="utf-8"), encoding="utf-8"
    )

    report = msa_v2_metrics.calculate_metrics(
        scratch,
        since="20261209",
        until="20261216",
        changelog_path=changelog,
        pull_requests=[
            _pull_request(
                41,
                "codex/feature-a",
                merged_at="2026-12-11T00:00:00Z",
                closed_at="2026-12-11T00:00:00Z",
                reviews=[{"author": {"login": "repo-owner"}, "state": "APPROVED"}],
            )
        ],
        owner_login="repo-owner",
    )

    denominator = _section(report, "denominator")
    counts = _section(report, "demand_counts")
    code_count = _section(cast(dict[str, object], counts["code"]), "value")
    continuations = _section(report, "continuations")
    confirmations = _section(report, "formal_database_confirmations")
    interventions = _section(report, "owner_interventions")
    assert denominator["value"] == 1
    assert code_count == 1
    assert continuations["observed_links_in_period"] == 1
    assert continuations["linked_to_selected_demands"] == 1
    assert continuations["demands_with_continuations"] == 1
    assert confirmations["observed_interactive_confirmations"] == 1
    assert _section(confirmations, "attributed_to_selected_demands")["value"] == 1
    assert interventions["count"] == 3


def test_code_and_data_or_ops_are_separately_counted_and_blocked_is_a_proxy(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / "scratch"
    _write_demand(
        scratch,
        "20261212",
        "code-demand",
        branch="codex/feature-b",
    )
    _write_demand(
        scratch,
        "20261212",
        "data-demand",
        branch=None,
        pr=None,
    )

    report = msa_v2_metrics.calculate_metrics(
        scratch,
        pull_requests=[
            _pull_request(
                42,
                "codex/feature-b",
                closed_at="2026-12-13T00:00:00Z",
            )
        ],
        owner_login="repo-owner",
        changelog_path=tmp_path / "empty.jsonl",
    )

    denominator = _section(report, "denominator")
    counts = _section(report, "demand_counts")
    assert denominator["value"] == 2
    assert _section(cast(dict[str, object], counts["code"]), "value") == 1
    assert _section(cast(dict[str, object], counts["data_or_ops"]), "value") == 1
    branch = _section(report, "branch_outcomes")
    assert branch["not_merged"] == 1
    assert branch["not_merged_rate"] == 1.0
    blocked = _section(report, "blocked_estimate")
    assert blocked["status"] == "PROXY"
    assert blocked["count"] == 1
    assert blocked["rate"] == 1.0


def test_missing_invalid_or_incomplete_owner_metadata_is_unknown(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / "scratch"
    missing = scratch / "run-guard-20261209" / "missing-owner"
    missing.mkdir(parents=True)
    invalid = scratch / "run-guard-20261210" / "invalid-owner"
    invalid.mkdir(parents=True)
    (invalid / "owner.json").write_text("{", encoding="utf-8")
    _write_demand(
        scratch,
        "20261211",
        "partial-owner",
        branch=None,
        omit_fields=("pr",),
    )

    report = msa_v2_metrics.calculate_metrics(scratch)

    denominator = _section(report, "denominator")
    coverage = _section(report, "coverage")
    counts = _section(report, "demand_counts")
    unknown = _section(cast(dict[str, object], counts["unknown"]), "value")
    assert denominator["value"] is None
    assert denominator["status"] == "UNKNOWN"
    assert coverage["invalid_or_missing_owner_records"] == 3
    assert unknown == 3
    assert _section(cast(dict[str, object], counts["code"]), "value") is None
    assert _section(cast(dict[str, object], counts["data_or_ops"]), "value") is None


def test_changelog_counts_only_interactive_authorization_and_marks_unmatched_rows(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / "scratch"
    _write_demand(
        scratch,
        "20261209",
        "demand-a",
        branch=None,
    )
    changelog = tmp_path / "MERGE_CHANGELOG.jsonl"
    rows = [
        {
            "authorization": "interactive terminal confirmation",
            "task_id": "demand-a",
            "time_utc": "2026-12-09T04:00:00Z",
        },
        {
            "authorization": "automated operation",
            "task_id": "demand-a",
            "time_utc": "2026-12-09T04:00:00Z",
        },
        {
            "authorization": "interactive terminal confirmation",
            "time_utc": "2026-12-09T05:00:00Z",
        },
    ]
    changelog.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")

    report = msa_v2_metrics.calculate_metrics(
        scratch,
        since="20261209",
        until="20261209",
        changelog_path=changelog,
        pull_requests=[],
        owner_login="repo-owner",
    )

    confirmations = _section(report, "formal_database_confirmations")
    attribution = _section(confirmations, "attributed_to_selected_demands")
    assert confirmations["observed_interactive_confirmations"] == 2
    assert attribution["observed"] == 1
    assert attribution["value"] is None
    assert attribution["status"] == "PARTIAL"
    assert confirmations["unattributed_or_unmatched_rows"] == 1


def test_date_filter_uses_guard_day_and_does_not_count_out_of_window_root(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / "scratch"
    _write_demand(scratch, "20261209", "root", branch=None)
    _write_demand(
        scratch,
        "20261210",
        "continuation",
        branch=None,
        continued_from="root",
    )

    report = msa_v2_metrics.calculate_metrics(
        scratch,
        since="20261210",
        until="20261210",
        pull_requests=[],
        changelog_path=tmp_path / "empty.jsonl",
    )

    denominator = _section(report, "denominator")
    continuations = _section(report, "continuations")
    assert denominator["value"] == 0
    assert denominator["candidate_codes_in_period"] == 1
    assert continuations["observed_links_in_period"] == 1
    assert continuations["linked_to_selected_demands"] == 0


def test_invalid_date_filter_is_rejected(tmp_path: Path) -> None:
    try:
        msa_v2_metrics.calculate_metrics(tmp_path / "scratch", since="2026-12-09")
    except ValueError as exc:
        assert "YYYYMMDD" in str(exc)
    else:
        raise AssertionError("invalid date format should fail before filesystem scanning")
