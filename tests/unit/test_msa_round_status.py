from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from tools import msa_round_status as status


def scratch_tree(tmp_path: Path) -> tuple[Path, Path]:
    scratch = tmp_path / ".task-data" / "_scratch"
    round_dir = scratch / "next-round-20261216"
    round_dir.mkdir(parents=True)
    return scratch, round_dir


def write_prompt(round_dir: Path, name: str, body: str) -> Path:
    path = round_dir / name
    path.write_text(body, encoding="utf-8")
    return path


def add_owner(
    scratch: Path,
    date_dir: str,
    code: str,
    *,
    old_record: bool = False,
) -> Path:
    guard_dir = scratch / f"run-guard-{date_dir}" / code
    guard_dir.mkdir(parents=True)
    owner: dict[str, Any] = {
        "code": code,
        "goal": "fixture goal",
        "goal_normalized": "fixture-goal",
        "branch": "codex/fixture",
        "pr": None,
        "created_at": "2026-12-16T18:36:00+08:00",
        "pid": 123,
    }
    if not old_record:
        owner["continued_from"] = "previous-code"
    path = guard_dir / "owner.json"
    path.write_text(json.dumps(owner), encoding="utf-8")
    return path


def add_output(scratch: Path, code: str, date: str, status_text: str) -> Path:
    output = scratch / f"{code}-{date}"
    output.mkdir()
    (output / "summary.md").write_text(
        f"Title\nSTATUS: {status_text}\nSTATUS: LATER_STATUS\n", encoding="utf-8"
    )
    return output


def test_scans_both_guard_date_formats_and_ignores_helper_directories(
    tmp_path: Path,
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    code = "fixture-task"
    add_owner(scratch, "20261216", code, old_record=True)
    add_owner(scratch, "2026-12-16", code)
    add_owner(scratch, "20261216", "goal-fixture-task")
    add_owner(scratch, "20261216", "branch-codex__fixture-task")
    add_output(scratch, code, "20261216", "LOCAL_ARTIFACTS_COMPLETE")
    prompt = write_prompt(
        round_dir,
        "task.txt",
        "msa_start fixture-task --goal fixture-goal --branch codex/fixture --check-only &&\n"
        "msa_start fixture-task --continue-of prior --goal fixture-goal --branch codex/fixture",
    )

    result = status.analyze_prompt(prompt, scratch)

    assert result["status"] == "AMBIGUOUS"
    invocation = result["invocations"][0]
    assert invocation["goal"] == "fixture-goal"
    assert invocation["branch"] == "codex/fixture"
    assert invocation["continued_from"] == "prior"
    assert invocation["output_folders"][0]["status"] == "LOCAL_ARTIFACTS_COMPLETE"
    assert len(invocation["owners"]) == 2
    assert any("continued_from" not in item["owner"] for item in invocation["owners"])
    assert all(item["owner"]["code"] == code for item in invocation["owners"])


def test_unclaimed_and_claimed_without_output_are_distinct(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    add_owner(scratch, "20261216", "claimed")
    claimed = write_prompt(round_dir, "claimed.txt", "msa_start claimed --goal g")
    unclaimed = write_prompt(round_dir, "unclaimed.txt", "msa_start free --goal g --check-only")

    assert status.analyze_prompt(claimed, scratch)["status"] == "CLAIMED_NO_OUTPUT"
    unclaimed_result = status.analyze_prompt(unclaimed, scratch)
    assert unclaimed_result["status"] == "UNCLAIMED"
    assert unclaimed_result["invocations"] == []


def test_multiple_matching_output_folders_are_ambiguous(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    add_owner(scratch, "20261216", "many")
    add_output(scratch, "many", "20261216", "FIRST")
    add_output(scratch, "many", "20261217", "SECOND")
    prompt = write_prompt(round_dir, "many.txt", "msa_start many --goal g")

    result = status.analyze_prompt(prompt, scratch)

    assert result["status"] == "AMBIGUOUS"
    assert result["invocations"][0]["output_folders"] == [
        {
            "path": str(scratch / "many-20261216"),
            "status": "FIRST",
            "status_source": "summary.md",
        },
        {
            "path": str(scratch / "many-20261217"),
            "status": "SECOND",
            "status_source": "summary.md",
        },
    ]


def test_prefix_similar_codes_do_not_collide(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    add_output(scratch, "dx1n-preview-live", "20261216", "EXPECTED")
    add_output(scratch, "dx1n-preview-live-r2", "20261216", "OTHER")
    prompt = write_prompt(
        round_dir,
        "prefix.txt",
        "msa_start dx1n-preview-live --goal g",
    )

    invocation = status.analyze_prompt(prompt, scratch)["invocations"][0]

    assert [Path(item["path"]).name for item in invocation["output_folders"]] == [
        "dx1n-preview-live-20261216"
    ]
    assert invocation["output_folders"][0]["status"] == "EXPECTED"


def test_multiple_formal_calls_are_ambiguous_and_fields_are_parsed(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    prompt = write_prompt(
        round_dir,
        "two-starts.txt",
        "msa_start alpha --goal one --pr 10 --continue-of before\n"
        "msa_start beta --goal two --branch codex/beta",
    )

    result = status.analyze_prompt(prompt, scratch)

    assert result["status"] == "AMBIGUOUS"
    assert [item["code"] for item in result["invocations"]] == ["alpha", "beta"]
    assert result["invocations"][0]["pr"] == 10
    assert result["invocations"][0]["continued_from"] == "before"
    assert result["invocations"][1]["branch"] == "codex/beta"
    report_rows = status.render_markdown([result]).splitlines()
    assert len(report_rows) == 3
    assert report_rows[2].split(" | ")[6] == "AMBIGUOUS"


def test_output_without_status_is_present_with_an_explanation(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    (scratch / "unknown-status-20261216").mkdir()
    prompt = write_prompt(round_dir, "unknown-status.txt", "msa_start unknown-status --goal g")

    result = status.analyze_prompt(prompt, scratch)

    assert result["status"] == "OUTPUT_PRESENT"
    assert result["invocations"][0]["output_folders"][0]["status"] is None
    assert result["reasons"] == ["at least one output has no readable status field"]


def test_result_json_status_is_used_when_summary_is_absent(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    output = scratch / "json-result-20261216"
    output.mkdir()
    (output / "result.json").write_text('{"status":"BLOCKED"}', encoding="utf-8")
    prompt = write_prompt(round_dir, "json.txt", "msa_start json-result --goal g")

    invocation = status.analyze_prompt(prompt, scratch)["invocations"][0]

    assert invocation["output_folders"][0]["status"] == "BLOCKED"
    assert invocation["output_folders"][0]["status_source"] == "result.json"


def test_gh_lookup_uses_branch_and_reports_pr_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    add_owner(scratch, "20261216", "branch-task")
    prompt = write_prompt(
        round_dir,
        "branch.txt",
        "msa_start branch-task --goal g --branch codex/branch-task",
    )
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        assert kwargs.get("shell", False) is False
        return subprocess.CompletedProcess(
            args,
            0,
            '[{"number":123,"state":"OPEN","isDraft":true,"headRefName":"codex/branch-task"}]',
            "",
        )

    monkeypatch.setattr(status.subprocess, "run", fake_run)

    result = status.analyze_prompt(prompt, scratch, check_gh=True)

    assert result["status"] == "PR_OPEN"
    assert result["invocations"][0]["gh"]["prs"] == [
        {
            "number": 123,
            "state": "OPEN",
            "is_draft": True,
            "branch": "codex/branch-task",
        }
    ]
    assert calls[0][:4] == ["gh", "pr", "list", "--head"]


def test_report_output_is_confined_to_scratch(tmp_path: Path) -> None:
    scratch, _ = scratch_tree(tmp_path)
    safe = scratch / "report.md"
    assert status.write_output(safe, scratch, "report\n") == safe
    assert safe.read_text(encoding="utf-8") == "report\n"
    with pytest.raises(ValueError, match="beneath"):
        status.write_output(tmp_path / "outside.md", scratch, "blocked\n")
