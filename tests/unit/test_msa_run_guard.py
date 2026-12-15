"""Tests for the run guard CLI without touching repository scratch paths."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools" / "msa_run_guard.py"
TAIPEI = ZoneInfo("Asia/Taipei")


@pytest.fixture(autouse=True)
def isolate_guard_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "run-guard-root"
    monkeypatch.setenv("MSA_RUN_GUARD_ROOT", str(root))
    monkeypatch.setenv("MSA_RUN_GUARD_NOW", datetime.now(TAIPEI).isoformat())
    return root


def _run_guard(*arguments: str) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), *arguments],
        cwd=ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )


def test_same_identifier_is_rejected(isolate_guard_root: Path) -> None:
    first = _run_guard("same-task", "--goal", "same task target")
    second = _run_guard("same-task", "--goal", "same task target")

    assert first.returncode == 0
    assert second.returncode == 3
    assert f"EXISTS={isolate_guard_root / 'same-task'}" in second.stdout
    assert (isolate_guard_root / "same-task" / "owner.json").is_file()


def test_same_pr_is_rejected_and_new_identifier_is_rolled_back(
    isolate_guard_root: Path,
) -> None:
    first = _run_guard("task-a", "--pr", "600")
    second = _run_guard("task-b", "--pr", "600")

    assert first.returncode == 0
    assert second.returncode == 3
    assert f"EXISTS={isolate_guard_root / 'pr-600'}" in second.stdout
    assert not (isolate_guard_root / "task-b").exists()
    assert (isolate_guard_root / "task-a" / "owner.json").is_file()
    assert (isolate_guard_root / "pr-600" / "owner.json").is_file()


def test_same_branch_is_rejected_and_new_identifier_is_rolled_back(
    isolate_guard_root: Path,
) -> None:
    first = _run_guard("task-a", "--branch", "v2/shared-branch", "--goal", "first target")
    second = _run_guard("task-b", "--branch", "v2/shared-branch", "--goal", "second target")

    branch_guard = isolate_guard_root / "branch-v2__shared-branch"
    assert first.returncode == 0
    assert second.returncode == 3
    assert f"EXISTS={branch_guard}" in second.stdout
    assert not (isolate_guard_root / "task-b").exists()
    assert (isolate_guard_root / "task-a" / "owner.json").is_file()
    assert (branch_guard / "owner.json").is_file()


def test_same_goal_is_rejected(isolate_guard_root: Path) -> None:
    first = _run_guard("task-a", "--goal", "ranking-first-rate")
    second = _run_guard("task-b", "--goal", "ranking-first-rate")

    assert first.returncode == 0
    assert second.returncode == 3
    assert f"EXISTS={isolate_guard_root / 'goal-ranking-first-rate'}" in second.stdout
    assert not (isolate_guard_root / "task-b").exists()


def test_goal_is_normalized_with_nfkc_casefold_and_punctuation(
    isolate_guard_root: Path,
) -> None:
    fullwidth = "\uFF26\uFF4F\uFF4F\uFF3FBar"
    first = _run_guard("task-a", "--goal", fullwidth)
    second = _run_guard("task-b", "--goal", "foo bar")

    assert first.returncode == 0
    metadata = json.loads((isolate_guard_root / "task-a" / "owner.json").read_text())
    assert metadata["goal"] == "foo-bar"
    assert metadata["goal_normalized"] == "foo-bar"
    assert metadata["goal_raw"] == fullwidth
    assert second.returncode == 3


@pytest.mark.parametrize("date_format", ["compact", "legacy"])
@pytest.mark.parametrize("dimension", ["identifier", "branch", "goal"])
def test_recent_seven_day_lookback_checks_both_date_formats(
    isolate_guard_root: Path,
    tmp_path: Path,
    date_format: str,
    dimension: str,
) -> None:
    fixed_now = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])
    old_day = fixed_now.date() - timedelta(days=3)
    date_key = old_day.strftime("%Y%m%d" if date_format == "compact" else "%Y-%m-%d")
    old_root = tmp_path / f"run-guard-{date_key}"

    if dimension == "identifier":
        existing = old_root / "shared-id"
        command = ["shared-id", "--goal", "new target"]
    elif dimension == "branch":
        existing = old_root / "branch-v2__shared-branch"
        command = ["new-id", "--branch", "v2/shared-branch", "--goal", "new target"]
    else:
        existing = old_root / "goal-Mixed Target_Name"
        command = ["new-id", "--goal", "mixed target name"]
    existing.mkdir(parents=True)

    result = _run_guard(*command)

    assert result.returncode == 3
    assert f"EXISTS={existing}" in result.stdout


def test_similar_goal_is_blocked_at_jaccard_threshold_and_can_be_declared_distinct(
    isolate_guard_root: Path,
) -> None:
    original = "MSA r1 alpha_beta gamma 20261213"
    first = _run_guard("task-a", "--goal", original)
    blocked = _run_guard(
        "task-b",
        "--goal",
        "unified read-only alpha beta gamma v2 20261214",
    )
    distinct = _run_guard(
        "task-c",
        "--goal",
        "unified read-only alpha beta gamma v2 20261214",
        "--distinct-from",
        original,
    )

    assert first.returncode == 0
    assert blocked.returncode == 3
    assert f"SIMILAR={isolate_guard_root / 'task-a'}" not in blocked.stdout
    expected = isolate_guard_root / "goal-msa-r1-alpha-beta-gamma-20261213"
    assert f"SIMILAR={expected}" in blocked.stdout
    assert distinct.returncode == 0


def test_goal_is_required_unless_pr_or_continue_is_supplied(
    isolate_guard_root: Path,
) -> None:
    missing = _run_guard("no-goal")
    empty = _run_guard("empty-goal", "--goal", "___")
    pr_task = _run_guard("pr-task", "--pr", "612")

    assert missing.returncode == 2
    assert "goal is required" in missing.stderr
    assert empty.returncode == 2
    assert "normalizes to an empty value" in empty.stderr
    assert pr_task.returncode == 0


def test_continue_of_requires_recent_code_and_claims_only_new_identifier(
    isolate_guard_root: Path,
) -> None:
    original = _run_guard("original-task", "--goal", "ongoing work")
    missing = _run_guard("new-task", "--continue-of", "missing-task")
    continued = _run_guard(
        "new-task",
        "--continue-of",
        "original-task",
        "--goal",
        "new target metadata",
    )

    assert original.returncode == 0
    assert missing.returncode == 2
    assert "CONTINUE_NOT_FOUND=missing-task" in missing.stdout
    assert continued.returncode == 0
    assert (isolate_guard_root / "new-task" / "owner.json").is_file()
    assert not (isolate_guard_root / "goal-new-target-metadata").exists()
    metadata = json.loads((isolate_guard_root / "new-task" / "owner.json").read_text())
    assert metadata["continued_from"] == "original-task"
    assert metadata["goal"] == "new-target-metadata"


def test_release_frees_goal_and_branch_for_reoccupation(
    isolate_guard_root: Path,
) -> None:
    claimed = _run_guard("blocked-task", "--branch", "shared/branch", "--goal", "same target")
    released = _run_guard(
        "--release",
        "blocked-task",
        "--reason",
        "precondition failed before work",
    )
    marker = json.loads((isolate_guard_root / "blocked-task" / "RELEASED").read_text())
    reclaimed = _run_guard("retry-task", "--branch", "shared/branch", "--goal", "same target")

    assert claimed.returncode == 0
    assert released.returncode == 0
    assert marker["code"] == "blocked-task"
    assert marker["reason"] == "precondition failed before work"
    assert datetime.fromisoformat(marker["released_at"]).tzinfo is not None
    assert reclaimed.returncode == 0
    assert (
        isolate_guard_root / "goal-same-target" / "claims" / "retry-task" / "owner.json"
    ).is_file()


def test_same_identifier_with_changed_goal_prints_original_target(
    isolate_guard_root: Path,
) -> None:
    first = _run_guard("same-code", "--goal", "original_target")
    retry = _run_guard("same-code", "--goal", "different target")

    assert first.returncode == 0
    assert retry.returncode == 3
    assert "ORIGINAL_GOAL=original_target" in retry.stdout


def test_only_one_concurrent_claim_of_same_goal_succeeds() -> None:
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(_run_guard, "concurrent-a", "--goal", "one shared target"),
            executor.submit(_run_guard, "concurrent-b", "--goal", "one shared target"),
        ]
        results = [future.result() for future in futures]

    assert sorted(result.returncode for result in results) == [0, 3]


def test_g2_reproduces_missing_goal_case_from_pr_679_against_pr_682(
    isolate_guard_root: Path,
) -> None:
    legacy_id = isolate_guard_root / "v2-forward-scoreboard-cli"
    legacy_branch = isolate_guard_root / "branch-v2__forward-scoreboard-cli"
    legacy_id.mkdir(parents=True)
    legacy_branch.mkdir()
    owner = {
        "created_at": datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"]).isoformat(),
        "code": "v2-forward-scoreboard-cli",
        "pr": None,
        "branch": "v2/forward-scoreboard-cli",
        "goal": None,
    }
    (legacy_id / "owner.json").write_text(json.dumps(owner), encoding="utf-8")
    (legacy_branch / "owner.json").write_text(json.dumps(owner), encoding="utf-8")

    result = _run_guard(
        "v2-forward-scoreboard-cli-20261213",
        "--branch",
        "v2/forward-scoreboard-cli-20261213",
        "--goal",
        "unified read-only forward scoreboard CLI",
    )

    assert result.returncode == 3
    assert f"SIMILAR={legacy_id}" in result.stdout


def test_legacy_date_folder_collision_is_rejected(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    date_key = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"]).strftime("%Y-%m-%d")
    legacy_item = tmp_path / f"run-guard-{date_key}" / "legacy-task"
    legacy_item.parent.mkdir()
    legacy_item.mkdir()

    result = _run_guard("legacy-task", "--goal", "legacy target")

    assert result.returncode == 3
    assert f"EXISTS={legacy_item}" in result.stdout
    assert not (isolate_guard_root / "legacy-task").exists()


def test_owner_metadata_records_all_invocation_fields(isolate_guard_root: Path) -> None:
    result = _run_guard(
        "task-a",
        "--pr",
        "600",
        "--branch",
        "v2/guard",
        "--goal",
        "shared-target",
    )

    assert result.returncode == 0
    metadata = json.loads((isolate_guard_root / "task-a" / "owner.json").read_text())
    assert metadata["code"] == "task-a"
    assert metadata["pr"] == 600
    assert metadata["branch"] == "v2/guard"
    assert metadata["goal"] == "shared-target"
    assert isinstance(metadata["pid"], int)
    created_at = datetime.fromisoformat(metadata["created_at"])
    assert created_at.tzinfo is not None
    assert created_at.utcoffset() == datetime.now(TAIPEI).utcoffset()


def test_date_cannot_be_overridden_by_an_argument(isolate_guard_root: Path) -> None:
    result = _run_guard("task-a", "--date", "20000101")

    assert result.returncode == 2
    assert "unrecognized arguments: --date 20000101" in result.stderr
    assert not isolate_guard_root.exists()


def test_preview_cannot_be_abbreviated_into_a_silent_non_claim(isolate_guard_root: Path) -> None:
    assert _run_guard("task-a", "--check").returncode == 2
    assert not isolate_guard_root.exists()


def test_invalid_guard_root_is_not_a_successful_preview(isolate_guard_root: Path) -> None:
    isolate_guard_root.write_text("existing file")
    assert _run_guard("task-a", "--check-only").returncode == 1
    assert _run_guard("task-a").returncode == 1
    assert isolate_guard_root.read_text() == "existing file"
