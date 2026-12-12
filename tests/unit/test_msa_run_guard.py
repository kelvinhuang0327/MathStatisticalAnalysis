"""Tests for the run guard CLI without touching repository scratch paths."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime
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
    first = _run_guard("same-task")
    second = _run_guard("same-task")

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
    first = _run_guard("task-a", "--branch", "v2/shared-branch")
    second = _run_guard("task-b", "--branch", "v2/shared-branch")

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


def test_legacy_date_folder_collision_is_rejected(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    date_key = datetime.now(TAIPEI).strftime("%Y-%m-%d")
    legacy_item = tmp_path / f"run-guard-{date_key}" / "legacy-task"
    legacy_item.parent.mkdir()
    legacy_item.mkdir()

    result = _run_guard("legacy-task")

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
