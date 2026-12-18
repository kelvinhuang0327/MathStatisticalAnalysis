"""Tests for the run guard CLI without touching repository scratch paths."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier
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


def _run_guard(
    *arguments: str,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    if extra_env is not None:
        environment.update(extra_env)
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), *arguments],
        cwd=ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )


def _run_guards_concurrently(
    commands: tuple[tuple[str, ...], ...],
) -> list[subprocess.CompletedProcess[str]]:
    barrier = Barrier(len(commands) + 1)

    def run_after_barrier(*arguments: str) -> subprocess.CompletedProcess[str]:
        barrier.wait()
        return _run_guard(*arguments)

    with ThreadPoolExecutor(max_workers=len(commands)) as executor:
        futures = [executor.submit(run_after_barrier, *command) for command in commands]
        barrier.wait()
        return [future.result() for future in futures]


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
    fullwidth = "\uff26\uff4f\uff4f\uff3fBar"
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


@pytest.mark.parametrize("dimension", ["goal", "branch", "pr"])
def test_sibling_continuations_reject_same_normalized_target(
    isolate_guard_root: Path,
    dimension: str,
) -> None:
    source = _run_guard("source-task", "--goal", "source target")
    first_args = ["first-continuation", "--continue-of", "source-task"]
    second_args = ["second-continuation", "--continue-of", "source-task"]
    if dimension == "goal":
        first_args.extend(["--goal", "\uff26\uff4f\uff4f_Bar"])
        second_args.extend(["--goal", "foo bar"])
    elif dimension == "branch":
        first_args.extend(["--branch", "codex/shared-branch", "--goal", "first target"])
        second_args.extend(["--branch", "codex/shared-branch", "--goal", "second target"])
    else:
        first_args.extend(["--pr", "812", "--goal", "first target"])
        second_args.extend(["--pr", "812", "--goal", "second target"])

    first = _run_guard(*first_args)
    preview = _run_guard(*second_args, "--check-only")
    blocked = _run_guard(*second_args)

    assert source.returncode == first.returncode == 0
    assert preview.returncode == blocked.returncode == 3
    assert "EXISTS=" in preview.stdout
    assert "EXISTS=" in blocked.stdout
    assert not (isolate_guard_root / "second-continuation").exists()


def test_parent_itself_does_not_block_first_same_goal_continuation() -> None:
    source = _run_guard("source-task", "--goal", "shared target")
    continuation = _run_guard(
        "first-continuation",
        "--continue-of",
        "source-task",
        "--goal",
        "shared target",
    )

    assert source.returncode == continuation.returncode == 0


def test_check_only_for_continuation_is_read_only(tmp_path: Path) -> None:
    guard_root = tmp_path / "run-guard-root"
    environment = {
        "MSA_RUN_GUARD_ROOT": str(guard_root),
        "MSA_RUN_GUARD_NOW": datetime(2026, 12, 18, 12, tzinfo=TAIPEI).isoformat(),
    }
    source = _run_guard("source-task", "--goal", "source target", extra_env=environment)
    preview = _run_guard(
        "preview-continuation",
        "--continue-of",
        "source-task",
        "--goal",
        "candidate target",
        "--check-only",
        extra_env=environment,
    )

    assert source.returncode == preview.returncode == 0
    assert not (tmp_path / ".run-guard-continuation-locks").exists()
    assert not (guard_root / "preview-continuation").exists()


def test_malformed_owner_metadata_fails_closed_for_continuations(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    source = _run_guard("source-task", "--goal", "source target")
    now = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])
    old_root = tmp_path / f"run-guard-{now.date() - timedelta(days=1):%Y%m%d}"
    malformed = old_root / "uncertain-task"
    malformed.mkdir(parents=True)
    (malformed / "owner.json").write_text("{not-json", encoding="utf-8")
    preview = _run_guard(
        "new-continuation",
        "--continue-of",
        "source-task",
        "--goal",
        "candidate target",
        "--check-only",
    )

    assert source.returncode == 0
    assert preview.returncode == 3
    assert f"EXISTS={malformed / 'owner.json'}" in preview.stdout
    assert not (isolate_guard_root / "new-continuation").exists()


def test_distinct_sibling_targets_remain_parallel_and_released_target_is_free(
    isolate_guard_root: Path,
) -> None:
    source = _run_guard("source-task", "--goal", "source target")
    first = _run_guard(
        "first-continuation",
        "--continue-of",
        "source-task",
        "--branch",
        "codex/first-branch",
        "--goal",
        "first target",
    )
    second = _run_guard(
        "second-continuation",
        "--continue-of",
        "source-task",
        "--branch",
        "codex/second-branch",
        "--goal",
        "second target",
    )
    released = _run_guard(
        "--release",
        "first-continuation",
        "--reason",
        "synthetic release fixture",
    )
    replacement = _run_guard(
        "replacement-continuation",
        "--continue-of",
        "source-task",
        "--branch",
        "codex/first-branch",
        "--goal",
        "first target",
    )

    assert source.returncode == first.returncode == second.returncode == 0
    assert released.returncode == replacement.returncode == 0
    assert not (isolate_guard_root / "goal-first-target").exists()


def test_sibling_continuation_across_legacy_date_root_and_owner_format(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    now = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])
    old_root = tmp_path / f"run-guard-{now.date() - timedelta(days=2):%Y-%m-%d}"
    old_claim = old_root / "legacy-continuation"
    old_claim.mkdir(parents=True)
    (old_claim / "owner.json").write_text(
        json.dumps(
            {
                "code": "legacy-continuation",
                "continued_from": "source-task",
                "goal": "\uff26\uff4f\uff4f_Bar",
                "branch": None,
                "pr": None,
            }
        ),
        encoding="utf-8",
    )
    source = _run_guard("source-task", "--goal", "source target")
    preview = _run_guard(
        "new-continuation",
        "--continue-of",
        "source-task",
        "--goal",
        "foo bar",
        "--check-only",
    )

    assert source.returncode == 0
    assert preview.returncode == 3
    assert f"EXISTS={old_claim}" in preview.stdout
    assert not (isolate_guard_root / "new-continuation").exists()


def test_concurrent_same_parent_same_goal_allows_exactly_one_claim(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    source = _run_guard("source-task", "--goal", "source target")
    assert source.returncode == 0
    output_root = tmp_path / "distinct-output-roots"
    output_root.mkdir()
    results = _run_guards_concurrently(
        (
            (
                "concurrent-continuation-a",
                "--continue-of",
                "source-task",
                "--branch",
                "codex/continuation-a",
                "--goal",
                "same sibling target",
                "--output-root",
                str(output_root / "a"),
            ),
            (
                "concurrent-continuation-b",
                "--continue-of",
                "source-task",
                "--branch",
                "codex/continuation-b",
                "--goal",
                "same sibling target",
                "--output-root",
                str(output_root / "b"),
            ),
        )
    )

    assert sorted(result.returncode for result in results) == [0, 3]
    loser = next(result for result in results if result.returncode == 3)
    assert "EXISTS=" in loser.stdout
    assert (
        sum(
            (isolate_guard_root / code / "owner.json").is_file()
            for code in ("concurrent-continuation-a", "concurrent-continuation-b")
        )
        == 1
    )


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


def test_output_root_blocks_two_ordinary_claims_and_rolls_back_loser(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    output_root = tmp_path / "study-output"
    first = _run_guard(
        "writer-a",
        "--goal",
        "first unrelated target",
        "--output-root",
        str(output_root),
    )
    second = _run_guard(
        "writer-b",
        "--goal",
        "second unrelated target",
        "--output-root",
        str(output_root),
    )

    assert first.returncode == 0
    assert second.returncode == 3
    assert (isolate_guard_root / "writer-a" / "owner.json").is_file()
    assert not (isolate_guard_root / "writer-b").exists()
    assert not output_root.exists()
    owner = json.loads((isolate_guard_root / "writer-a" / "owner.json").read_text())
    assert owner["output_root_normalized"] == "study-output"
    assert isinstance(owner["output_root_key"], str)


def test_output_root_blocks_child_when_parent_claim_already_started(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    parent_root = tmp_path / "parent-output"
    child_root = parent_root / "child-output"
    parent = _run_guard(
        "parent-writer",
        "--goal",
        "parent output",
        "--output-root",
        str(parent_root),
    )
    assert parent.returncode == 0
    assert not parent_root.exists()

    # Model the owner starting its output after the guard reservation returns.
    parent_root.mkdir()
    child = _run_guard(
        "child-writer",
        "--goal",
        "nested child output",
        "--output-root",
        str(child_root),
    )

    assert child.returncode == 3
    assert "EXISTS=" in child.stdout
    assert not (isolate_guard_root / "child-writer").exists()
    assert not child_root.exists()


def test_output_root_parent_owner_blocks_valid_child_but_existing_parent_is_invalid(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    parent_root = tmp_path / "parent-output"
    child_root = parent_root / "child-output"
    parent = _run_guard(
        "parent-owner",
        "--goal",
        "parent output owner",
        "--output-root",
        str(parent_root),
    )
    assert parent.returncode == 0
    parent_root.mkdir()

    # A is now a valid parent for A/B and is held by parent-owner. A new
    # request for A itself is invalid because output roots must not exist.
    barrier = Barrier(3)

    def run_after_barrier(*arguments: str) -> subprocess.CompletedProcess[str]:
        barrier.wait()
        return _run_guard(*arguments)

    with ThreadPoolExecutor(max_workers=2) as executor:
        parent_future = executor.submit(
            run_after_barrier,
            "parent-contender",
            "--goal",
            "second parent output",
            "--output-root",
            str(parent_root),
        )
        child_future = executor.submit(
            run_after_barrier,
            "child-contender",
            "--goal",
            "nested child output",
            "--output-root",
            str(child_root),
        )
        barrier.wait()
        parent_attempt = parent_future.result()
        child_attempt = child_future.result()

    assert parent_attempt.returncode == 2
    assert child_attempt.returncode == 3
    assert not (isolate_guard_root / "parent-contender").exists()
    assert not (isolate_guard_root / "child-contender").exists()
    assert not child_root.exists()


def test_output_root_child_first_makes_parent_request_invalid(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    parent_root = tmp_path / "parent-output"
    parent_root.mkdir()
    child_root = parent_root / "child-output"

    child = _run_guard(
        "child-owner",
        "--goal",
        "nested child output",
        "--output-root",
        str(child_root),
    )
    parent = _run_guard(
        "parent-contender",
        "--goal",
        "parent output",
        "--output-root",
        str(parent_root),
    )

    # Once A exists, a new parent claim is rejected by the existing-path
    # contract. It must not be mistaken for a successful overlap check.
    assert child.returncode == 0
    assert parent.returncode == 2
    assert (isolate_guard_root / "child-owner" / "owner.json").is_file()
    assert not (isolate_guard_root / "parent-contender").exists()


def test_output_root_allows_non_overlapping_sibling_subdirectories(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    parent = tmp_path / "existing-parent"
    parent.mkdir()
    first = _run_guard(
        "sibling-a",
        "--goal",
        "first sibling output",
        "--output-root",
        str(parent / "a"),
    )
    second = _run_guard(
        "sibling-b",
        "--goal",
        "second sibling output",
        "--output-root",
        str(parent / "b"),
    )

    assert first.returncode == second.returncode == 0
    assert (isolate_guard_root / "sibling-a" / "owner.json").is_file()
    assert (isolate_guard_root / "sibling-b" / "owner.json").is_file()
    assert not (parent / "a").exists()
    assert not (parent / "b").exists()


def test_output_root_blocks_normal_against_continue_of_claim(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    output_root = tmp_path / "shared-output"
    original = _run_guard("original", "--goal", "source task")
    normal = _run_guard(
        "normal-writer",
        "--goal",
        "normal goal",
        "--output-root",
        str(output_root),
    )
    continued = _run_guard(
        "continued-writer",
        "--continue-of",
        "original",
        "--goal",
        "continued goal",
        "--output-root",
        str(output_root),
    )

    assert original.returncode == normal.returncode == 0
    assert continued.returncode == 3
    assert not (isolate_guard_root / "continued-writer").exists()
    assert not output_root.exists()


def test_output_root_synchronously_blocks_ordinary_against_continue(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    source = _run_guard("continue-source", "--goal", "source task")
    output_root = tmp_path / "ordinary-continue-race"
    assert source.returncode == 0

    results = _run_guards_concurrently(
        (
            (
                "ordinary-race",
                "--branch",
                "codex/ordinary-race",
                "--goal",
                "ordinary unrelated target",
                "--output-root",
                str(output_root),
            ),
            (
                "continued-race",
                "--continue-of",
                "continue-source",
                "--branch",
                "codex/continued-race",
                "--goal",
                "continuation unrelated target",
                "--output-root",
                str(output_root),
            ),
        )
    )

    assert sorted(result.returncode for result in results) == [0, 3]
    loser = next(result for result in results if result.returncode == 3)
    assert "output-root-" in loser.stdout
    assert (
        sum(
            (isolate_guard_root / code / "owner.json").is_file()
            for code in ("ordinary-race", "continued-race")
        )
        == 1
    )
    if results[0].returncode == 3:
        assert not (isolate_guard_root / "ordinary-race").exists()
        assert not (isolate_guard_root / "branch-codex__ordinary-race").exists()
        assert not (isolate_guard_root / "goal-ordinary-unrelated-target").exists()
    else:
        assert not (isolate_guard_root / "continued-race").exists()
    assert not output_root.exists()


def test_output_root_synchronously_blocks_distinct_continuations(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    source_a = _run_guard("source-a", "--goal", "first source task")
    source_b = _run_guard("source-b", "--goal", "second source task")
    output_root = tmp_path / "continue-continue-race"
    assert source_a.returncode == source_b.returncode == 0

    results = _run_guards_concurrently(
        (
            (
                "continued-race-a",
                "--continue-of",
                "source-a",
                "--branch",
                "codex/continued-race-a",
                "--goal",
                "first continuation target",
                "--output-root",
                str(output_root),
            ),
            (
                "continued-race-b",
                "--continue-of",
                "source-b",
                "--branch",
                "codex/continued-race-b",
                "--goal",
                "second continuation target",
                "--output-root",
                str(output_root),
            ),
        )
    )

    assert sorted(result.returncode for result in results) == [0, 3]
    loser = next(result for result in results if result.returncode == 3)
    assert "output-root-" in loser.stdout
    assert (
        sum(
            (isolate_guard_root / code / "owner.json").is_file()
            for code in ("continued-race-a", "continued-race-b")
        )
        == 1
    )
    loser_code = "continued-race-a" if results[0].returncode == 3 else "continued-race-b"
    assert not (isolate_guard_root / loser_code).exists()
    assert not output_root.exists()


def test_output_root_blocks_two_continue_of_claims_but_distinct_roots_work(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    original = _run_guard("original", "--goal", "source task")
    shared = tmp_path / "shared-output"
    first = _run_guard(
        "continued-a",
        "--continue-of",
        "original",
        "--goal",
        "first continuation",
        "--output-root",
        str(shared),
    )
    blocked = _run_guard(
        "continued-b",
        "--continue-of",
        "original",
        "--goal",
        "second continuation",
        "--output-root",
        str(shared),
    )
    different = _run_guard(
        "continued-c",
        "--continue-of",
        "original",
        "--goal",
        "third continuation",
        "--output-root",
        str(tmp_path / "different-output"),
    )

    assert original.returncode == first.returncode == different.returncode == 0
    assert blocked.returncode == 3
    assert not (isolate_guard_root / "continued-b").exists()
    assert not shared.exists()
    assert not (tmp_path / "different-output").exists()


def test_output_root_is_not_claimed_by_check_only(isolate_guard_root: Path, tmp_path: Path) -> None:
    fresh_root = tmp_path / "fresh-preview-output"
    fresh_preview = _run_guard(
        "fresh-preview",
        "--goal",
        "fresh preview",
        "--output-root",
        str(fresh_root),
        "--check-only",
    )
    output_root = tmp_path / "preview-output"
    claimed = _run_guard(
        "writer",
        "--goal",
        "preview target",
        "--output-root",
        str(output_root),
    )
    preview = _run_guard(
        "preview",
        "--goal",
        "another target",
        "--output-root",
        str(output_root),
        "--check-only",
    )

    assert fresh_preview.returncode == 0
    assert not (isolate_guard_root / "fresh-preview").exists()
    assert not fresh_root.exists()
    assert claimed.returncode == 0
    assert preview.returncode == 3
    assert not (isolate_guard_root / "preview").exists()
    assert not output_root.exists()


def test_output_root_claim_has_atomic_concurrent_winner(
    isolate_guard_root: Path, tmp_path: Path
) -> None:
    output_root = tmp_path / "race-output"
    results = _run_guards_concurrently(
        (
            (
                "race-a",
                "--branch",
                "codex/race-a",
                "--goal",
                "first unrelated target",
                "--output-root",
                str(output_root),
            ),
            (
                "race-b",
                "--branch",
                "codex/race-b",
                "--goal",
                "second unrelated target",
                "--output-root",
                str(output_root),
            ),
        )
    )

    assert sorted(result.returncode for result in results) == [0, 3]
    loser = next(result for result in results if result.returncode == 3)
    assert "output-root-" in loser.stdout
    assert (
        sum((isolate_guard_root / code / "owner.json").is_file() for code in ("race-a", "race-b"))
        == 1
    )
    if results[0].returncode == 3:
        assert not (isolate_guard_root / "race-a").exists()
        assert not (isolate_guard_root / "branch-codex__race-a").exists()
        assert not (isolate_guard_root / "goal-first-unrelated-target").exists()
    else:
        assert not (isolate_guard_root / "race-b").exists()
        assert not (isolate_guard_root / "branch-codex__race-b").exists()
        assert not (isolate_guard_root / "goal-second-unrelated-target").exists()
    assert not output_root.exists()


@pytest.mark.parametrize(
    "path_kind",
    ["relative", "parent", "scratch", "outside", "existing_file", "existing_dir", "symlink"],
)
def test_output_root_rejects_unsafe_or_existing_paths(
    isolate_guard_root: Path,
    tmp_path: Path,
    path_kind: str,
) -> None:
    if path_kind == "relative":
        output_root = Path("relative-output")
    elif path_kind == "parent":
        output_root = tmp_path / ".." / "escape"
    elif path_kind == "scratch":
        output_root = tmp_path
    elif path_kind == "outside":
        output_root = tmp_path.parent / "outside-output"
    elif path_kind == "existing_file":
        output_root = tmp_path / "existing-file"
        output_root.write_text("keep", encoding="utf-8")
    elif path_kind == "existing_dir":
        output_root = tmp_path / "existing-directory"
        output_root.mkdir()
    else:
        target = tmp_path / "symlink-target"
        target.mkdir()
        output_root = tmp_path / "symlink-parent" / "new-output"
        output_root.parent.symlink_to(target, target_is_directory=True)

    result = _run_guard(
        "unsafe",
        "--goal",
        "unsafe target",
        "--output-root",
        str(output_root),
    )
    assert result.returncode == 2
    assert "--output-root" in result.stderr
    assert not (isolate_guard_root / "unsafe").exists()


def test_output_root_claim_normalizes_case_and_unicode_equivalence(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    output_parent = tmp_path / "Output"
    output_parent.mkdir()
    case_alias_parent = tmp_path / "output"
    case_alias_preexists = case_alias_parent.exists()
    if not case_alias_preexists:
        case_alias_parent.mkdir()

    # macOS's default filesystem resolves these parents to the same directory;
    # Linux keeps two directories, so create both before testing the guard's
    # platform-independent case-folded claim key.
    assert output_parent.samefile(case_alias_parent) is case_alias_preexists

    first_root = output_parent / "Café"
    case_equivalent_root = case_alias_parent / "Café"
    unicode_equivalent_root = output_parent / "Cafe\u0301"
    first = _run_guard(
        "writer-a",
        "--goal",
        "first target",
        "--output-root",
        str(first_root),
    )
    second = _run_guard(
        "writer-b",
        "--goal",
        "second target",
        "--output-root",
        str(case_equivalent_root),
    )
    third = _run_guard(
        "writer-c",
        "--goal",
        "third target",
        "--output-root",
        str(unicode_equivalent_root),
    )

    assert first.returncode == 0
    assert second.returncode == 3
    assert third.returncode == 3
    assert not first_root.exists()
    assert not case_equivalent_root.exists()
    assert not unicode_equivalent_root.exists()
    metadata = json.loads((isolate_guard_root / "writer-a" / "owner.json").read_text())
    assert metadata["output_root_normalized"] == "output/café"


def test_output_root_claim_survives_day_boundary(isolate_guard_root: Path, tmp_path: Path) -> None:
    old_now = "2026-12-16T23:59:00+08:00"
    new_now = "2026-12-17T00:01:00+08:00"
    old_root = tmp_path / "run-guard-20261216"
    new_root = tmp_path / "run-guard-20261217"
    output_root = tmp_path / "cross-day-output"
    first = _run_guard(
        "day-one",
        "--goal",
        "first day",
        "--output-root",
        str(output_root),
        extra_env={"MSA_RUN_GUARD_ROOT": str(old_root), "MSA_RUN_GUARD_NOW": old_now},
    )
    second = _run_guard(
        "day-two",
        "--goal",
        "second day",
        "--output-root",
        str(output_root),
        extra_env={"MSA_RUN_GUARD_ROOT": str(new_root), "MSA_RUN_GUARD_NOW": new_now},
    )

    assert first.returncode == 0
    assert second.returncode == 3
    metadata = json.loads((old_root / "day-one" / "owner.json").read_text())
    claim_path = old_root / f"output-root-{metadata['output_root_key']}"
    assert f"EXISTS={claim_path}" in second.stdout
    assert not (new_root / "day-two").exists()


def test_releasing_output_claim_allows_a_new_writer(
    isolate_guard_root: Path, tmp_path: Path
) -> None:
    output_root = tmp_path / "released-output"
    first = _run_guard(
        "first-writer",
        "--goal",
        "first target",
        "--output-root",
        str(output_root),
    )
    released = _run_guard("--release", "first-writer")
    second = _run_guard(
        "second-writer",
        "--goal",
        "second target",
        "--output-root",
        str(output_root),
    )

    assert first.returncode == released.returncode == second.returncode == 0
    assert (isolate_guard_root / "first-writer" / "RELEASED").is_file()
    assert (isolate_guard_root / "second-writer" / "owner.json").is_file()
