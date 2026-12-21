"""Synthetic tests for the read-only task summary header checker."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools" / "msa_summary_check.py"


def _summary(
    *,
    status: str = "REPORTED",
    revision: str = "a1b2c3d",
    observed_at: str = "2026-12-21T12:34:56+08:00",
    next_step: str | None = "Review the completed report",
) -> str:
    return "\n".join(
        (
            f"STATUS: {status}",
            "repo: MathStatisticalAnalysis",
            "code: report-header-linter",
            f"revision: {revision}",
            f"observed_at: {observed_at}",
            "CHANGED: Added a read-only summary checker.",
            "VERIFIED: Synthetic focused checks passed.",
            "NOT RUN: Full repository suite.",
            f"NEXT: {next_step}" if next_step is not None else "NEXT:",
            "",
            "Additional report text may follow.",
        )
    )


def _run_summary(path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), str(path)],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )


def _diagnostic(result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    assert len(result.stdout.splitlines()) == 1
    return json.loads(result.stdout)


def test_accepts_compliant_reported_header(tmp_path: Path) -> None:
    summary = tmp_path / "summary.md"
    original = _summary()
    summary.write_text(original, encoding="utf-8")

    result = _run_summary(summary)

    assert result.returncode == 0
    assert _diagnostic(result) == {"ok": True, "missing_fields": [], "violations": []}
    assert summary.read_text(encoding="utf-8") == original


def test_accepts_compliant_blocked_header_with_reason_and_next(tmp_path: Path) -> None:
    summary = tmp_path / "blocked-summary.md"
    summary.write_text(
        _summary(status="BLOCKED upstream evidence is unavailable"), encoding="utf-8"
    )

    result = _run_summary(summary)

    assert result.returncode == 0
    assert _diagnostic(result)["ok"] is True


@pytest.mark.parametrize("status", ["LOCAL", "COMPLETE", "ACCEPTED"])
def test_rejects_unrecognized_or_self_acceptance_status(tmp_path: Path, status: str) -> None:
    summary = tmp_path / "invalid-status.md"
    summary.write_text(_summary(status=status), encoding="utf-8")

    result = _run_summary(summary)

    assert result.returncode == 1
    diagnostic = _diagnostic(result)
    assert {"field": "STATUS", "reason": "unsupported_status"} in diagnostic["violations"]


def test_rejects_duplicate_status(tmp_path: Path) -> None:
    summary = tmp_path / "duplicate-status.md"
    text = _summary().replace("STATUS: REPORTED\n", "STATUS: REPORTED\nSTATUS: PASS\n", 1)
    summary.write_text(text, encoding="utf-8")

    result = _run_summary(summary)

    assert result.returncode == 1
    assert {"field": "STATUS", "reason": "duplicate"} in _diagnostic(result)["violations"]


def test_rejects_observed_at_without_timezone(tmp_path: Path) -> None:
    summary = tmp_path / "naive-observation.md"
    summary.write_text(_summary(observed_at="2026-12-21T12:34:56"), encoding="utf-8")

    result = _run_summary(summary)

    assert result.returncode == 1
    assert {"field": "observed_at", "reason": "invalid_iso8601_timestamp"} in _diagnostic(result)[
        "violations"
    ]


def test_rejects_invalid_revision(tmp_path: Path) -> None:
    summary = tmp_path / "invalid-revision.md"
    summary.write_text(_summary(revision="not-a-git-sha"), encoding="utf-8")

    result = _run_summary(summary)

    assert result.returncode == 1
    assert {"field": "revision", "reason": "invalid_git_sha"} in _diagnostic(result)["violations"]


@pytest.mark.parametrize(
    ("status", "next_step", "expected_field", "expected_reason"),
    [
        ("BLOCKED", "Resume after access is restored", "STATUS", "missing_reason"),
        ("BLOCKED data is missing", None, "NEXT", "required_for_status"),
        ("FAILED", "Retry after correcting the input", "STATUS", "missing_reason"),
        ("FAILED validation failed", None, "NEXT", "required_for_status"),
    ],
)
def test_rejects_blocked_or_failed_without_reason_or_next(
    tmp_path: Path,
    status: str,
    next_step: str | None,
    expected_field: str,
    expected_reason: str,
) -> None:
    summary = tmp_path / "incomplete-blocker.md"
    summary.write_text(_summary(status=status, next_step=next_step), encoding="utf-8")

    result = _run_summary(summary)

    assert result.returncode == 1
    assert {"field": expected_field, "reason": expected_reason} in _diagnostic(result)["violations"]


def test_rejects_bullet_prefixed_field(tmp_path: Path) -> None:
    summary = tmp_path / "bulleted-summary.md"
    summary.write_text(_summary().replace("STATUS:", "- STATUS:", 1), encoding="utf-8")

    result = _run_summary(summary)

    assert result.returncode == 1
    diagnostic = _diagnostic(result)
    assert "STATUS" in diagnostic["missing_fields"]
    assert {"field": "STATUS", "reason": "bullet_prefix"} in diagnostic["violations"]


def test_rejects_empty_file(tmp_path: Path) -> None:
    summary = tmp_path / "empty-summary.md"
    summary.write_text("", encoding="utf-8")

    result = _run_summary(summary)

    assert result.returncode == 1
    diagnostic = _diagnostic(result)
    assert diagnostic["missing_fields"]
    assert {"field": "file", "reason": "empty"} in diagnostic["violations"]


def test_rejects_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target.md"
    link = tmp_path / "summary-link.md"
    target.write_text(_summary(), encoding="utf-8")
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")

    result = _run_summary(link)

    assert result.returncode == 2
    assert {"field": "file", "reason": "symlink"} in _diagnostic(result)["violations"]


def test_usage_error_is_single_line_json_with_exit_two() -> None:
    result = subprocess.run(
        [sys.executable, "-B", str(SCRIPT)],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert {"field": "arguments", "reason": "expected_one_summary_path"} in _diagnostic(result)[
        "violations"
    ]
