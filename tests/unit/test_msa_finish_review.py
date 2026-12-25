"""Tests for review-only file references recorded during task finish."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import ModuleType
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools" / "msa_run_guard.py"
TAIPEI = ZoneInfo("Asia/Taipei")


def _run_guard(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment["MSA_RUN_GUARD_ROOT"] = str(root / "run-guard")
    environment["MSA_RUN_GUARD_NOW"] = datetime(2026, 12, 23, 12, 0, tzinfo=TAIPEI).isoformat()
    environment["MSA_RUN_GUARD_FREE_BYTES"] = str(4 * 1024**3)
    environment["GIT_CONFIG_GLOBAL"] = "/dev/null"
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), *arguments],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def _guard_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("msa_run_guard_review_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_review_path_accepts_exact_sources_and_scratch_items(tmp_path: Path) -> None:
    module = _guard_module()
    scratch = tmp_path / "_scratch"
    source_path = "src/lottolab/application/replay.py"
    absolute_scratch_path = str(scratch / "task-123" / "evidence.json")

    assert module._normalize_review_path(source_path, scratch_root=scratch) == source_path
    assert (
        module._normalize_review_path(absolute_scratch_path, scratch_root=scratch)
        == absolute_scratch_path
    )


@pytest.mark.parametrize(
    "value",
    [
        "../src/secret.py",
        "src/../data/secret.py",
        "./src/app.py",
        "data/db.py",
        ".git/hooks/pre-commit.py",
        ".task-data/file.py",
        "src/*.py",
        "src/app.txt",
        "--option.py",
        "src/app.py\n",
        "src\\app.py",
    ],
)
def test_review_path_rejects_unsafe_or_non_source_relative_paths(
    tmp_path: Path,
    value: str,
) -> None:
    module = _guard_module()
    with pytest.raises(ValueError):
        module._normalize_review_path(value, scratch_root=tmp_path / "_scratch")


def test_absolute_review_path_must_be_a_specific_item_in_scratch(tmp_path: Path) -> None:
    module = _guard_module()
    scratch = tmp_path / "_scratch"
    invalid_values = (
        str(scratch),
        str(scratch.parent),
        str(scratch / "run-guard-20261223" / "task" / "evidence.json"),
        str(scratch / "ledger" / "README.md"),
        str(tmp_path / "outside" / "evidence.json"),
        str(scratch / "task" / ".." / "evidence.json"),
    )

    for value in invalid_values:
        with pytest.raises(ValueError):
            module._normalize_review_path(value, scratch_root=scratch)


def test_finish_records_deduplicated_review_paths_without_opening_targets(tmp_path: Path) -> None:
    scratch = tmp_path / "_scratch"
    absolute_path = str(scratch / "prior-task" / "report.json")
    relative_path = "src/lottolab/application/replay.py"

    claimed = _run_guard(tmp_path, "review-finish", "--goal", "review path finish")
    finished = _run_guard(
        tmp_path,
        "--finish",
        "review-finish",
        "--result",
        "#123",
        "--review-path",
        relative_path,
        "--review-path",
        absolute_path,
        "--review-path",
        relative_path,
    )
    marker = tmp_path / "run-guard" / "review-finish" / "DONE"

    assert claimed.returncode == 0, claimed.stderr
    assert finished.returncode == 0, finished.stderr
    recorded = json.loads(marker.read_text(encoding="utf-8"))
    assert recorded["review_paths"] == [relative_path, absolute_path]
    assert not Path(absolute_path).exists()

    unchanged = marker.read_bytes()
    repeated = _run_guard(
        tmp_path,
        "--finish",
        "review-finish",
        "--result",
        "123",
        "--review-path",
        "src/lottolab/new_file.py",
    )
    assert repeated.returncode == 0 and "ALREADY_DONE=" in repeated.stdout
    assert marker.read_bytes() == unchanged


def test_review_path_is_rejected_outside_finish(tmp_path: Path) -> None:
    result = _run_guard(
        tmp_path,
        "review-not-finish",
        "--goal",
        "review path only on finish",
        "--review-path",
        "src/lottolab/application/replay.py",
    )

    assert result.returncode == 2
    assert "--review-path can only be used with --finish" in result.stderr
    assert not (tmp_path / "run-guard" / "review-not-finish" / "DONE").exists()
