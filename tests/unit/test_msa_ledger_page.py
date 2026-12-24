from __future__ import annotations

import fcntl
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest
from tools import msa_ledger_page as ledger


def _task(
    code: str,
    *,
    created_at: str,
    continued_from: str | None = None,
    done: dict[str, object] | None = None,
    owner_fields: dict[str, object] | None = None,
) -> dict[str, object]:
    owner: dict[str, object] = {
        "code": code,
        "created_at": created_at,
        "continued_from": continued_from,
        "goal": f"goal {code}",
    }
    if owner_fields:
        owner.update(owner_fields)
    return {
        "code": code,
        "owner": owner,
        "done": done,
        "released": False,
        "root_day": created_at,
    }


def test_continuation_chain_keeps_latest_row_and_counts_legacy_records() -> None:
    records = [
        _task("old-root", created_at="2020-01-01T00:00:00+08:00"),
        _task(
            "child",
            created_at="2026-12-22T10:00:00+08:00",
            continued_from="root",
            done={"code": "child", "finished_at": "2026-12-22T10:05:00+08:00", "reason": "blocked"},
        ),
        _task("root", created_at="2026-12-21T10:00:00+08:00"),
    ]

    chains = ledger.build_chains(records)

    assert len(chains) == 2
    chain_sizes = [row["chain_size"] for row in chains]
    assert all(isinstance(size, int) for size in chain_sizes)
    assert sum(cast(int, size) for size in chain_sizes) == len(records)
    latest = next(row for row in chains if row["code"] == "child")
    assert latest["chain_size"] == 2
    assert latest["collapsed_rows"] == 1
    assert latest["next_step"] == "未填下一步"
    old = next(row for row in chains if row["code"] == "old-root")
    assert old["status"] == "進行中"
    assert old["last_activity"] == "2020-01-01T00:00:00+08:00"


def test_scan_uses_helper_owner_as_alias_without_counting_index_name(tmp_path: Path) -> None:
    guard = tmp_path / "run-guard-20261223"
    task = guard / "task-a"
    task.mkdir(parents=True)
    (task / "owner.json").write_text(
        json.dumps({"code": "task-a", "created_at": "2026-12-23T09:00:00+08:00"}),
        encoding="utf-8",
    )
    helper = guard / "continued-parent-branch-hash" / "claims" / "task-a"
    helper.mkdir(parents=True)
    (helper / "owner.json").write_text(
        json.dumps({"code": "task-a", "created_at": "2026-12-23T09:00:00+08:00"}),
        encoding="utf-8",
    )
    helper_owner = guard / "branch-index-hash"
    helper_owner.mkdir()
    (helper_owner / "owner.json").write_text(
        json.dumps(
            {
                "code": "task-b",
                "created_at": "2026-12-23T09:05:00+08:00",
                "goal": "helper indexed task",
            }
        ),
        encoding="utf-8",
    )
    old_task = tmp_path / "run-guard-20261220" / "legacy-a"
    old_task.mkdir(parents=True)
    (old_task / "owner.json").write_text(
        json.dumps({"code": "legacy-a", "created_at": "2026-12-20T09:00:00+08:00"}),
        encoding="utf-8",
    )

    chains, count, legacy_count, issues = ledger.scan_run_guard(tmp_path)

    assert count == 3
    assert legacy_count == 1
    assert len(chains) == 3
    assert not issues


def test_pr_readiness_handles_merged_closed_and_incomplete_checks() -> None:
    base = {
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "isDraft": False,
        "reviewDecision": "APPROVED",
        "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
    }

    assert ledger.is_mergeable_pr(cast(dict[str, object], dict(base)))
    assert not ledger.is_mergeable_pr({**base, "state": "MERGED"})
    assert not ledger.is_mergeable_pr({**base, "state": "CLOSED"})
    assert not ledger.is_mergeable_pr({**base, "reviewDecision": "REVIEW_REQUIRED"})
    assert not ledger.is_mergeable_pr({**base, "statusCheckRollup": [{"status": "IN_PROGRESS"}]})


def test_fetch_prs_joins_light_history_with_open_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    responses = [
        [
            {"number": 7, "title": "Open", "url": "https://example.test/7", "state": "OPEN"},
            {"number": 8, "title": "Merged", "url": "https://example.test/8", "state": "MERGED"},
            {"number": 9, "title": "Closed", "url": "https://example.test/9", "state": "CLOSED"},
        ],
        [
            {
                "number": 7,
                "title": "Open",
                "url": "https://example.test/7",
                "state": "OPEN",
                "isDraft": False,
                "mergeable": "MERGEABLE",
                "reviewDecision": "APPROVED",
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            }
        ],
    ]
    commands: list[list[str]] = []

    def fake_run(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, json.dumps(responses[len(commands) - 1]), "")

    monkeypatch.setattr(ledger.subprocess, "run", fake_run)
    prs, error = ledger.fetch_pull_requests(tmp_path)

    assert error is None
    assert prs is not None and len(prs) == 3
    indexed = {cast(int, pr["number"]): pr for pr in prs}
    assert ledger.is_mergeable_pr(indexed[7])
    assert not ledger.is_mergeable_pr(indexed[8])
    assert not ledger.is_mergeable_pr(indexed[9])
    assert [command[4] for command in commands] == ["all", "open"]


def test_cleanup_age_uses_twenty_and_thirty_six_hour_boundaries() -> None:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)

    assert ledger.cleanup_refresh_due(
        {"observed_at": (now - timedelta(hours=20, seconds=1)).isoformat()}, now
    )
    assert not ledger.cleanup_refresh_due(
        {"observed_at": (now - timedelta(hours=20)).isoformat()}, now
    )
    cleanup = {"observed_at": (now - timedelta(hours=37)).isoformat()}
    assert ledger.cleanup_is_expired(cleanup, now)


def test_space_alerts_latch_once_and_clear_at_twelve_gib() -> None:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    state, alerts = ledger.evaluate_space_alerts({}, now=now, free_bytes=9 * ledger.GIB)
    assert len(alerts) == 1
    again, alerts = ledger.evaluate_space_alerts(
        state, now=now + timedelta(seconds=10), free_bytes=9 * ledger.GIB
    )
    assert alerts == []
    cleared, alerts = ledger.evaluate_space_alerts(
        again, now=now + timedelta(minutes=2), free_bytes=12 * ledger.GIB
    )
    assert alerts == []
    assert cleared["active"] == []
    _urgent, alerts = ledger.evaluate_space_alerts(
        cleared, now=now + timedelta(minutes=3), free_bytes=4 * ledger.GIB
    )
    assert any("緊急" in message for message in alerts)
    low, alerts = ledger.evaluate_space_alerts(
        {}, now=now + timedelta(minutes=4), free_bytes=9 * ledger.GIB
    )
    assert alerts and "緊急" not in alerts[0]
    urgent, alerts = ledger.evaluate_space_alerts(
        low, now=now + timedelta(minutes=5), free_bytes=4 * ledger.GIB
    )
    assert len(alerts) == 2
    assert "緊急" in alerts[0]
    assert "減少" in alerts[1]
    _same_urgent, alerts = ledger.evaluate_space_alerts(
        urgent, now=now + timedelta(minutes=6), free_bytes=4 * ledger.GIB
    )
    assert alerts == []


def test_rapid_space_drop_is_reported_once_within_an_hour() -> None:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    state, alerts = ledger.evaluate_space_alerts({}, now=now, free_bytes=15 * ledger.GIB)
    assert alerts == []
    state, alerts = ledger.evaluate_space_alerts(
        state, now=now + timedelta(minutes=30), free_bytes=11 * ledger.GIB
    )
    assert any("減少" in message for message in alerts)
    _state, alerts = ledger.evaluate_space_alerts(
        state, now=now + timedelta(minutes=31), free_bytes=11 * ledger.GIB
    )
    assert alerts == []


def test_rapid_space_drop_uses_peak_reading_within_last_hour() -> None:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    state, alerts = ledger.evaluate_space_alerts({}, now=now, free_bytes=15 * ledger.GIB)
    assert alerts == []
    state, alerts = ledger.evaluate_space_alerts(
        state, now=now + timedelta(minutes=20), free_bytes=13 * ledger.GIB
    )
    assert alerts == []
    _state, alerts = ledger.evaluate_space_alerts(
        state, now=now + timedelta(minutes=40), free_bytes=11 * ledger.GIB
    )
    assert any("減少" in message for message in alerts)


def test_no_gh_uses_prior_pr_snapshot_and_page_updates_in_place(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    scratch = repo / ".task-data" / "_scratch"
    guard = scratch / "run-guard-20261223" / "task-a"
    guard.mkdir(parents=True)
    (guard / "owner.json").write_text(
        json.dumps(
            {"code": "task-a", "created_at": "2026-12-23T12:00:00+08:00", "branch": "feature/a"}
        ),
        encoding="utf-8",
    )
    (guard / "DONE").write_text(
        json.dumps(
            {
                "code": "task-a",
                "finished_at": "2026-12-23T12:10:00+08:00",
                "outcome": "PARTIAL",
                "reason": "blocked",
                "next_by": "owner",
                "result": str(scratch / "task-output"),
            }
        ),
        encoding="utf-8",
    )
    (scratch / "task-output").mkdir()
    ledger_dir = scratch / "ledger"
    now = datetime(2026, 12, 23, 12, 30, 5, tzinfo=UTC)
    prs = [
        {
            "number": 7,
            "title": "Good PR",
            "url": "https://github.com/example/repo/pull/7",
            "state": "OPEN",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "reviewDecision": "APPROVED",
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            "headRefName": "feature/a",
        }
    ]

    def live(_repo: Path) -> tuple[list[dict[str, object]], None]:
        return cast(list[dict[str, object]], prs), None

    changed, _alerts, _elapsed = ledger.update_page(
        repo_root=repo,
        scratch_root=scratch,
        ledger_dir=ledger_dir,
        now=now,
        pr_fetcher=live,
        free_bytes_reader=lambda _path: 13 * ledger.GIB,
    )
    assert changed
    first_page = (ledger_dir / "README.md").read_text(encoding="utf-8")
    assert "可合併 PR" in first_page and "#7" in first_page
    assert "交由 Owner 的下一步" in first_page
    assert "未填下一步" in first_page
    assert "[task-output](../task-output)" in first_page

    changed, _alerts, _elapsed = ledger.update_page(
        repo_root=repo,
        scratch_root=scratch,
        ledger_dir=ledger_dir,
        now=now + timedelta(seconds=4),
        pr_fetcher=live,
        free_bytes_reader=lambda _path: 13 * ledger.GIB,
    )
    assert not changed

    changed, _alerts, _elapsed = ledger.update_page(
        repo_root=repo,
        scratch_root=scratch,
        ledger_dir=ledger_dir,
        now=now + timedelta(seconds=8),
        pr_fetcher=lambda _repo: (None, "gh missing"),
        free_bytes_reader=lambda _path: 13 * ledger.GIB,
    )
    assert changed
    page = (ledger_dir / "README.md").read_text(encoding="utf-8")
    assert "沿用快照" in page
    assert "#7" in page
    assert sorted(path.name for path in ledger_dir.iterdir()) == ["README.md", "state.json"]


def test_page_space_sample_is_stable_within_five_minute_bucket(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    scratch = repo / ".task-data" / "_scratch"
    scratch.mkdir(parents=True)
    ledger_dir = scratch / "ledger"
    now = datetime(2026, 12, 23, 12, 30, 5, tzinfo=UTC)

    def empty_prs(_repo: Path) -> tuple[list[dict[str, object]], None]:
        return [], None

    def run(at: datetime, free: int) -> tuple[bool, list[str], float]:
        return ledger.update_page(
            repo_root=repo,
            scratch_root=scratch,
            ledger_dir=ledger_dir,
            now=at,
            pr_fetcher=empty_prs,
            free_bytes_reader=lambda _path: free,
        )

    changed, _alerts, _elapsed = run(now, 12 * ledger.GIB)
    assert changed
    changed, _alerts, _elapsed = run(now + timedelta(minutes=2), 20 * ledger.GIB)
    assert not changed
    assert "12.0 GiB" in (ledger_dir / "README.md").read_text(encoding="utf-8")
    changed, _alerts, _elapsed = run(now + timedelta(minutes=5), 20 * ledger.GIB)
    assert changed
    assert "20.0 GiB" in (ledger_dir / "README.md").read_text(encoding="utf-8")


def test_fetch_prs_returns_unavailable_when_gh_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing_gh(*_args: object, **_kwargs: object) -> None:
        raise FileNotFoundError("gh not found")

    monkeypatch.setattr(ledger.subprocess, "run", missing_gh)
    prs, error = ledger.fetch_pull_requests(tmp_path)

    assert prs is None
    assert error == "gh not found"


def test_concurrent_later_process_exits_without_touching_page(tmp_path: Path) -> None:
    scratch = tmp_path / "_scratch"
    scratch.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    ledger_dir = scratch / "ledger"
    ledger_dir.mkdir()
    state_path = ledger_dir / "state.json"
    state_path.write_text("{}\n", encoding="utf-8")
    with state_path.open("a+", encoding="utf-8") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        def forbidden(_repo: Path) -> tuple[list[dict[str, object]] | None, str | None]:
            raise AssertionError("must not run")

        changed, alerts, _elapsed = ledger.update_page(
            repo_root=repo,
            scratch_root=scratch,
            ledger_dir=ledger_dir,
            pr_fetcher=forbidden,
            free_bytes_reader=lambda _path: 20 * ledger.GIB,
        )
        assert not changed
        assert alerts == []
        assert not (ledger_dir / "README.md").exists()


def test_reclaim_summary_keeps_unknown_private_bytes_unknown(tmp_path: Path) -> None:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    summary = ledger.summarize_reclaim_plan(
        {
            "status": "COMPLETE",
            "counts": {"SCRATCH_DELETE_NOW": 1},
            "items": [
                {
                    "path": "/scratch/old-run",
                    "category": "SCRATCH_DELETE_NOW",
                    "reason": "older than 7 days",
                    "logical_bytes": 100,
                    "private_bytes": None,
                }
            ],
        },
        observed_at=now,
        plan_path=tmp_path / "plan",
    )
    groups = cast(dict[str, object], summary["groups"])
    clear = cast(dict[str, object], groups["clear"])
    assert clear["count"] == 1
    assert clear["logical_bytes"] == 100
    assert clear["private_bytes"] is None


def test_auto_refreshes_cleanup_after_twenty_hours_and_then_reuses_snapshot(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / "_scratch"
    scratch.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    ledger_dir = scratch / "ledger"
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    old_cleanup: dict[str, object] = {
        "observed_at": (now - timedelta(hours=21)).isoformat(),
        "groups": {},
    }
    ledger_dir.mkdir()
    (ledger_dir / "state.json").write_text(json.dumps({"cleanup": old_cleanup}), encoding="utf-8")
    calls: list[datetime] = []

    def refresh(at: datetime) -> dict[str, object]:
        calls.append(at)
        return {
            "observed_at": at.isoformat(),
            "plan_path": str(tmp_path / "plan"),
            "groups": {},
        }

    def empty_prs(_repo: Path) -> tuple[list[dict[str, object]], None]:
        return [], None

    def free_space(_path: Path) -> int:
        return 20 * ledger.GIB

    def run(at: datetime) -> tuple[bool, list[str], float]:
        return ledger.update_page(
            repo_root=repo,
            scratch_root=scratch,
            ledger_dir=ledger_dir,
            now=at,
            pr_fetcher=empty_prs,
            free_bytes_reader=free_space,
            cleanup_refresh=refresh,
            auto=True,
        )

    run(now)
    assert calls == [now]
    run(now + timedelta(minutes=1))
    assert calls == [now]


def test_page_stays_under_line_limit_and_reports_omitted_chains(tmp_path: Path) -> None:
    records = [
        {
            "code": f"task-{index}",
            "target": f"target {index}",
            "status": "進行中",
            "next_step": "查不到",
            "chain_size": 1,
            "last_activity": "2026-12-23T12:00:00+08:00",
        }
        for index in range(200)
    ]
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)

    page = ledger.render_page(
        now=now,
        free_bytes=20 * ledger.GIB,
        records=cast(list[dict[str, object]], records),
        task_count=200,
        legacy_no_done_count=0,
        scan_issues=[],
        prs=[],
        pr_snapshot_at=None,
        pr_stale=False,
        cleanup=None,
        repo_root=tmp_path,
        ledger_dir=tmp_path / "_scratch" / "ledger",
    )

    assert len(page.splitlines()) <= 150
    assert "另有 170 筆" in page
    assert "20.0 GiB" in page


def test_page_lists_existing_large_clear_candidates_from_full_task_chain(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    scratch = repo / ".task-data" / "_scratch"
    output_root = scratch / "large-output"
    output_root.mkdir(parents=True)
    large_file = output_root / "kept-for-ledger.bin"
    with large_file.open("wb") as stream:
        stream.truncate(100 * 1024**2)
    records = [
        _task(
            "large-parent",
            created_at="2026-12-22T12:00:00+08:00",
            done={
                "code": "large-parent",
                "finished_at": "2026-12-22T12:10:00+08:00",
                "large_files": [
                    {
                        "relative_path": "kept-for-ledger.bin",
                        "bytes": 100 * 1024**2,
                        "classification": "CLEAR_CANDIDATE",
                        "keep_reason": None,
                    },
                    {
                        "relative_path": "removed.bin",
                        "bytes": 100 * 1024**2,
                        "classification": "CLEAR_CANDIDATE",
                        "keep_reason": None,
                    },
                    {
                        "relative_path": "retained.bin",
                        "bytes": 100 * 1024**2,
                        "classification": "RETAINED",
                        "keep_reason": "needed for comparison",
                    },
                ],
            },
            owner_fields={"output_root_path": str(output_root)},
        ),
        _task(
            "large-child",
            created_at="2026-12-23T12:00:00+08:00",
            continued_from="large-parent",
            owner_fields={"output_root_path": str(scratch / "child-output")},
        ),
    ]
    chains = ledger.build_chains(records)

    page = ledger.render_page(
        now=datetime(2026, 12, 23, 12, 0, tzinfo=UTC),
        free_bytes=20 * ledger.GIB,
        records=chains,
        task_count=2,
        legacy_no_done_count=0,
        scan_issues=[],
        prs=[],
        pr_snapshot_at=None,
        pr_stale=False,
        cleanup=None,
        repo_root=repo,
        ledger_dir=scratch / "ledger",
    )

    assert str(large_file) in page
    assert "msa_delete.py" in page
    assert "實際釋放量以 msa_delete 預覽為準" in page
    assert "removed.bin" not in page
    assert "retained.bin" not in page
