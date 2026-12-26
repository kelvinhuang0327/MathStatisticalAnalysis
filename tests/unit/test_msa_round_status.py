from __future__ import annotations

import hashlib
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


def add_data_owner(scratch: Path, date_dir: str, code: str, output_root: Path) -> Path:
    guard_dir = scratch / f"run-guard-{date_dir}" / code
    guard_dir.mkdir(parents=True)
    normalized = output_root.relative_to(scratch).as_posix().casefold()
    owner: dict[str, Any] = {
        "code": code,
        "goal": "fixture goal",
        "goal_normalized": "fixture-goal",
        "branch": None,
        "continued_from": None,
        "output_root_normalized": normalized,
        "output_root_key": hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
    }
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


def test_completion_distinguishes_merged_without_done_from_unmerged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    add_owner(scratch, "20261216", "merged-task")
    add_owner(scratch, "20261216", "unmerged-task")
    prompt = write_prompt(
        round_dir,
        "tasks.txt",
        "msa_start merged-task --goal fixture-goal --branch codex/fixture\n"
        "msa_start unmerged-task --goal fixture-goal --branch codex/fixture\n",
    )

    def inferred(path: Path, owner: dict[str, object]) -> bool:
        return path.name == "merged-task" and owner.get("branch") == "codex/fixture"

    monkeypatch.setattr(status, "_inferred_done", inferred)
    result = status.analyze_prompt(prompt, scratch)

    assert result["status"] == "AMBIGUOUS"
    assert result["invocations"][0]["completion"]["reason"] == "PR 已合併\uFF0C沒有結案紀錄"
    assert result["invocations"][0]["status"] == "PR_MERGED_NO_DONE"
    assert result["invocations"][1]["completion"]["status"] == "NOT_FINISHED"
    assert result["invocations"][1]["completion"]["reason"] == "尚未結案 找不到 DONE 記錄"

def test_unclaimed_and_claimed_without_output_are_distinct(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    add_owner(scratch, "20261216", "claimed")
    claimed = write_prompt(
        round_dir,
        "claimed.txt",
        "msa_start claimed --goal fixture-goal --branch codex/fixture --continue-of previous-code",
    )
    unclaimed = write_prompt(round_dir, "unclaimed.txt", "msa_start free --goal g --check-only")

    claimed_result = status.analyze_prompt(claimed, scratch)
    assert claimed_result["status"] == "CLAIMED_NO_OUTPUT"
    assert claimed_result["claim_status"] == "CLAIMED"
    assert claimed_result["evidence_status"] == "UNKNOWN"
    unclaimed_result = status.analyze_prompt(unclaimed, scratch)
    assert unclaimed_result["status"] == "UNCLAIMED"
    assert unclaimed_result["invocations"] == []
    assert unclaimed_result["claim_status"] == "UNCLAIMED"


def test_check_only_without_claim_target_is_unknown_when_owner_exists(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    add_owner(scratch, "20261216", "owned-preview")
    prompt = write_prompt(
        round_dir,
        "owned-preview.txt",
        "msa_start owned-preview --goal g --check-only",
    )

    result = status.analyze_prompt(prompt, scratch)

    assert result["claim_status"] == "UNKNOWN"
    assert any("no claim target" in reason for reason in result["claim_reasons"])


@pytest.mark.parametrize(
    "command",
    ["msa_start free --check-only", "msa_start free --goal '' --check-only"],
)
def test_check_only_without_a_goal_is_not_unclaimed(tmp_path: Path, command: str) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    prompt = write_prompt(round_dir, "missing-goal.txt", command)

    result = status.analyze_prompt(prompt, scratch)

    assert result["claim_status"] == "UNKNOWN"


@pytest.mark.parametrize("option_style", ["separate", "equals"])
def test_data_task_without_branch_requires_exact_output_root(
    tmp_path: Path, option_style: str
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    code = "data-task"
    target = scratch / f"{code}-20261216"
    add_data_owner(scratch, "20261216", code, target)
    option = f"--output-root {target}" if option_style == "separate" else f"--output-root={target}"
    prompt = write_prompt(
        round_dir,
        f"{option_style}.txt",
        f"msa_start {code} --goal fixture-goal {option}",
    )

    result = status.analyze_prompt(prompt, scratch)

    assert result["claim_status"] == "CLAIMED"
    assert result["status"] == "CLAIMED_NO_OUTPUT"
    assert result["invocations"][0]["output_root"] == str(target)


def test_check_only_data_task_can_confirm_an_existing_exact_claim(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    code = "preview-data"
    target = scratch / f"{code}-20261216"
    add_data_owner(scratch, "20261216", code, target)
    prompt = write_prompt(
        round_dir,
        "preview-data.txt",
        f"msa_start {code} --goal fixture-goal --output-root {target} --check-only",
    )

    result = status.analyze_prompt(prompt, scratch)

    assert result["claim_status"] == "CLAIMED"
    assert result["status"] == "CLAIMED_NO_OUTPUT"
    assert result["invocations"] == []


@pytest.mark.parametrize(
    ("output_argument", "expected_claim"),
    [
        ("relative/path", "UNKNOWN"),
        ("{outside_prefix}", "UNKNOWN"),
        ("{traversal}", "UNKNOWN"),
        ("conflicting", "AMBIGUOUS"),
    ],
)
def test_data_claim_rejects_unsafe_or_conflicting_output_roots(
    tmp_path: Path, output_argument: str, expected_claim: str
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    code = "safe-data"
    target = scratch / f"{code}-20261216"
    add_data_owner(scratch, "20261216", code, target)
    outside_prefix = scratch.parent / f"{scratch.name}-other" / target.name
    traversal = scratch / ".." / "outside" / target.name
    if output_argument == "conflicting":
        options = f"--output-root {target} --output-root {target}-other"
    else:
        options = "--output-root " + output_argument.format(
            outside_prefix=outside_prefix, traversal=traversal
        )
    prompt = write_prompt(
        round_dir,
        f"{expected_claim}.txt",
        f"msa_start {code} --goal fixture-goal {options}",
    )

    result = status.analyze_prompt(prompt, scratch)

    assert result["claim_status"] == expected_claim


def test_data_claim_requires_complete_consistent_owner_and_unique_record(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    code = "incomplete-data"
    target = scratch / f"{code}-20261216"
    owner_path = add_data_owner(scratch, "20261216", code, target)
    owner = json.loads(owner_path.read_text(encoding="utf-8"))
    del owner["continued_from"]
    owner_path.write_text(json.dumps(owner), encoding="utf-8")
    prompt = write_prompt(
        round_dir,
        "incomplete-data.txt",
        f"msa_start {code} --goal fixture-goal --output-root {target}",
    )

    incomplete = status.analyze_prompt(prompt, scratch)
    assert incomplete["claim_status"] == "UNKNOWN"

    owner_path.write_text(
        json.dumps(
            {
                "code": code,
                "goal_normalized": "fixture-goal",
                "branch": None,
                "continued_from": None,
                "output_root_normalized": target.relative_to(scratch).as_posix(),
                "output_root_key": "0" * 64,
            }
        ),
        encoding="utf-8",
    )
    malformed = status.analyze_prompt(prompt, scratch)
    assert malformed["claim_status"] == "UNKNOWN"

    add_data_owner(scratch, "2026-12-17", code, target)
    multiple = status.analyze_prompt(prompt, scratch)
    assert multiple["claim_status"] == "AMBIGUOUS"


@pytest.mark.parametrize(
    "owner_bytes",
    [
        b'{"code":"owner-json","code":"SECRET_OWNER","goal":"fixture goal"}',
        b'{"code":"SECRET_OWNER","code":"owner-json","goal":"fixture goal"}',
        b'{"code":"owner-json","co\\u0064e":"SECRET_OWNER","goal":"fixture goal"}',
        b'{"code":"owner-json","code":"owner-json","goal":"fixture goal"}',
        b'{"code":"owner-json","meta":{"key":"one","key":"SECRET_OWNER"}}',
        b"{not-json",
        b"\xff",
        b"[]",
    ],
)
def test_invalid_or_ambiguous_owner_json_is_unknown_and_redacted(
    tmp_path: Path, owner_bytes: bytes
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    owner_path = add_owner(scratch, "20261216", "owner-json")
    owner_path.write_bytes(owner_bytes)
    prompt = write_prompt(
        round_dir,
        "owner-json.txt",
        "msa_start owner-json --goal fixture-goal --branch codex/fixture",
    )

    result = status.analyze_prompt(prompt, scratch)

    assert result["claim_status"] == "UNKNOWN"
    owner_record = result["invocations"][0]["owners"][0]
    assert owner_record["owner"] is None
    assert owner_record["error"] in {
        "owner.json is unreadable or invalid",
        "owner.json is not an object",
    }
    assert "SECRET_OWNER" not in json.dumps(result)


@pytest.mark.parametrize(
    "result_bytes",
    [
        b'{"status":"PASS","status":"SECRET_RESULT"}',
        b'{"status":"SECRET_RESULT","status":"PASS"}',
        b'{"sta\\u0074us":"PASS","status":"SECRET_RESULT"}',
        b'{"status":"PASS","status":"PASS"}',
        b'{"status":"PASS","details":{"key":"one","key":"SECRET_RESULT"}}',
        b"{not-json",
        b"\xff",
        b"[]",
    ],
)
def test_invalid_or_ambiguous_result_json_does_not_supply_status(
    tmp_path: Path, result_bytes: bytes
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    output = scratch / "ambiguous-result-20261216"
    output.mkdir()
    (output / "result.json").write_bytes(result_bytes)
    prompt = write_prompt(
        round_dir, "ambiguous-result.txt", "msa_start ambiguous-result --goal fixture-goal"
    )

    result = status.analyze_prompt(prompt, scratch)

    folder = result["invocations"][0]["output_folders"][0]
    assert result["status"] == "OUTPUT_PRESENT"
    assert folder["status"] is None
    assert folder["status_source"] is None
    assert folder["error"] in {
        "result.json is unreadable or invalid",
        "result.json has no top-level status field",
    }
    assert "SECRET_RESULT" not in json.dumps(result)


def test_summary_status_remains_authoritative_when_result_json_is_ambiguous(
    tmp_path: Path,
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    output = add_output(scratch, "summary-priority", "20261216", "SUMMARY_PASS")
    (output / "result.json").write_text(
        '{"status":"PASS","status":"SECRET_RESULT"}', encoding="utf-8"
    )
    prompt = write_prompt(
        round_dir, "summary-priority.txt", "msa_start summary-priority --goal fixture-goal"
    )

    result = status.analyze_prompt(prompt, scratch)

    folder = result["invocations"][0]["output_folders"][0]
    assert folder["status"] == "SUMMARY_PASS"
    assert folder["status_source"] == "summary.md"
    assert folder.get("error") is None
    assert "SECRET_RESULT" not in json.dumps(result)


def test_branchless_claim_cannot_be_forged_with_a_branch_or_prefix_code(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    target = scratch / "data-task-20261216"
    add_data_owner(scratch, "20261216", "data-task", target)
    forged = write_prompt(
        round_dir,
        "forged-branch.txt",
        f"msa_start data-task --goal fixture-goal --branch codex/fake --output-root {target}",
    )
    prefix = write_prompt(
        round_dir,
        "prefix-code.txt",
        f"msa_start data-task-extra --goal fixture-goal --output-root {target}",
    )

    assert status.analyze_prompt(forged, scratch)["claim_status"] != "CLAIMED"
    assert status.analyze_prompt(prefix, scratch)["claim_status"] == "UNCLAIMED"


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


@pytest.mark.parametrize(
    ("body", "expected_codes"),
    [
        ("msa_start --finish finished-task --result 12 --outcome COMPLETED", []),
        ("msa_start --release released-task", []),
        ("msa_start --attempt-summary --days 7", []),
        (
            "This explanation mentions msa_start in prose and describes how it works.",
            [],
        ),
        ("msa_start is the documented name of the command.", []),
        (
            "msa_start first-task --goal one\nmsa_start second-task --goal two",
            ["first-task", "second-task"],
        ),
    ],
)
def test_only_formal_start_invocations_count_as_work(
    tmp_path: Path, body: str, expected_codes: list[str]
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    prompt = write_prompt(round_dir, "invocation-kinds.txt", body)

    result = status.analyze_prompt(prompt, scratch)

    assert [item["code"] for item in result["invocations"]] == expected_codes
    if len(expected_codes) == 2:
        assert result["status"] == "AMBIGUOUS"
        assert result["reasons"] == ["multiple formal msa_start calls found (2)"]


def test_done_record_is_exposed_in_markdown_json_and_compact(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    code = "finished-task"
    owner_path = add_owner(scratch, "20261216", code)
    done_path = owner_path.parent / "DONE"
    done = {
        "code": code,
        "finished_at": "2026-12-16T19:20:00+08:00",
        "outcome": "PARTIAL",
        "reason": "follow-up remains",
        "result": "/.task-data/_scratch/finished/result.txt",
    }
    done_path.write_text(json.dumps(done), encoding="utf-8")
    prompt = write_prompt(round_dir, "finished.txt", f"msa_start {code} --goal fixture-goal")

    result = status.analyze_prompt(prompt, scratch)
    completion = result["invocations"][0]["completion"]

    assert completion == {"status": "DONE", **done, "path": str(done_path), "error": None}
    assert "follow-up remains" in status.render_markdown([result])
    assert _private_helper("_compact_result")(result)["completion"] == completion


def test_missing_and_invalid_done_records_are_distinguished(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    missing_code = "not-finished"
    add_owner(scratch, "20261216", missing_code)
    invalid_code = "invalid-done"
    invalid_owner = add_owner(scratch, "20261216", invalid_code)
    (invalid_owner.parent / "DONE").write_text("{broken", encoding="utf-8")
    missing_prompt = write_prompt(
        round_dir, "missing.txt", f"msa_start {missing_code} --goal fixture-goal"
    )
    invalid_prompt = write_prompt(
        round_dir, "invalid.txt", f"msa_start {invalid_code} --goal fixture-goal"
    )

    missing = status.analyze_prompt(missing_prompt, scratch)["invocations"][0]["completion"]
    invalid = status.analyze_prompt(invalid_prompt, scratch)["invocations"][0]["completion"]

    assert missing["status"] == "NOT_FINISHED"
    assert missing["reason"] == "尚未結案 找不到 DONE 記錄"
    assert invalid["status"] == "UNKNOWN"
    assert invalid["error"] == "DONE is unreadable or invalid"


def test_done_record_does_not_follow_symlinks(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    code = "linked-done"
    owner = add_owner(scratch, "20261216", code)
    external = tmp_path / "external-done"
    external.write_text(
        json.dumps(
            {
                "code": code,
                "finished_at": "2026-12-16T19:20:00+08:00",
                "outcome": "COMPLETED",
                "reason": "external",
                "result": "123",
            }
        ),
        encoding="utf-8",
    )
    (owner.parent / "DONE").symlink_to(external)
    prompt = write_prompt(round_dir, "linked.txt", f"msa_start {code} --goal fixture-goal")

    completion = status.analyze_prompt(prompt, scratch)["invocations"][0]["completion"]

    assert completion["status"] == "UNKNOWN"
    assert completion["error"] == "DONE is not a regular file"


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


def test_merged_pr_without_acceptance_does_not_prove_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    add_owner(scratch, "20261216", "merged-unverified")
    add_output(scratch, "merged-unverified", "20261216", "COMPLETED")
    prompt = write_prompt(
        round_dir,
        "merged-unverified.txt",
        "msa_start merged-unverified --goal fixture-goal --branch codex/fixture "
        "--continue-of previous-code",
    )

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert args[:3] == ["gh", "pr", "list"]
        return subprocess.CompletedProcess(
            args,
            0,
            '[{"number":123,"state":"MERGED","isDraft":false,"headRefName":"codex/fixture"}]',
            "",
        )

    monkeypatch.setattr(status.subprocess, "run", fake_run)

    result = status.analyze_prompt(prompt, scratch, check_gh=True)

    assert result["invocations"][0]["status"] == "PR_MERGED"
    assert result["invocations"][0]["evidence_status"] == "UNKNOWN"


def test_done_result_selects_matching_pr_when_branch_has_multiple_merged_prs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    code = "follow-up-merged"
    owner = add_owner(scratch, "20261216", code)
    (owner.parent / "DONE").write_text(
        json.dumps(
            {
                "code": code,
                "finished_at": "2026-12-16T19:20:00+08:00",
                "outcome": "COMPLETED",
                "reason": "completed",
                "result": "#123",
            }
        ),
        encoding="utf-8",
    )
    prompt = write_prompt(
        round_dir,
        "multiple-prs.txt",
        f"msa_start {code} --goal fixture-goal --branch codex/fixture",
    )

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert args[:3] == ["gh", "pr", "list"]
        return subprocess.CompletedProcess(
            args,
            0,
            '[{"number":122,"state":"MERGED","isDraft":false,"headRefName":"codex/fixture"},'
            '{"number":123,"state":"MERGED","isDraft":false,"headRefName":"codex/fixture"}]',
            "",
        )

    monkeypatch.setattr(status.subprocess, "run", fake_run)

    result = status.analyze_prompt(prompt, scratch, check_gh=True)
    invocation = result["invocations"][0]

    assert invocation["status"] == "PR_MERGED"
    assert len(invocation["gh"]["prs"]) == 2
    assert invocation["gh"]["selected_pr"]["number"] == 123
    assert invocation["gh"]["selection_basis"] == "DONE.result"


def test_report_output_is_confined_to_scratch(tmp_path: Path) -> None:
    scratch, _ = scratch_tree(tmp_path)
    safe = scratch / "report.md"
    assert status.write_output(safe, scratch, "report\n") == safe
    assert safe.read_text(encoding="utf-8") == "report\n"
    with pytest.raises(ValueError, match="beneath"):
        status.write_output(tmp_path / "outside.md", scratch, "blocked\n")


def test_unique_check_only_with_exact_owner_is_claim_evidence(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    add_owner(scratch, "20261216", "preview-task")
    prompt = write_prompt(
        round_dir,
        "preview.txt",
        "msa_start preview-task --goal fixture-goal --branch codex/fixture "
        "--continue-of previous-code --check-only",
    )

    result = status.analyze_prompt(prompt, scratch)

    assert result["invocations"] == []
    assert result["claim_status"] == "CLAIMED"
    assert result["status"] == "CLAIMED_NO_OUTPUT"
    assert result["claim_basis"] == [str(scratch / "run-guard-20261216/preview-task/owner.json")]


@pytest.mark.parametrize(
    "command",
    [
        "msa_start wrong-goal --goal other --branch codex/fixture --continue-of previous-code",
        "msa_start wrong-upstream --goal fixture-goal --branch codex/fixture "
        "--continue-of forged-parent",
    ],
)
def test_owner_with_wrong_goal_or_upstream_does_not_prove_claim(
    tmp_path: Path, command: str
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    code = command.split()[1]
    add_owner(scratch, "20261216", code)
    prompt = write_prompt(round_dir, f"{code}.txt", command)

    result = status.analyze_prompt(prompt, scratch)

    assert result["claim_status"] == "UNCLAIMED"
    assert result["claim_basis"] == []


def test_multiple_exact_owner_sources_are_ambiguous(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    add_owner(scratch, "20261216", "many-owners")
    add_owner(scratch, "2026-12-16", "many-owners")
    prompt = write_prompt(
        round_dir,
        "many-owners.txt",
        "msa_start many-owners --goal fixture-goal --branch codex/fixture "
        "--continue-of previous-code",
    )

    result = status.analyze_prompt(prompt, scratch)

    assert result["claim_status"] == "AMBIGUOUS"
    assert len(result["claim_basis"]) == 2


def test_legacy_summary_pass_is_output_but_not_acceptance_evidence(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    add_owner(scratch, "20261216", "summary-only")
    add_output(scratch, "summary-only", "20261216", "PASS")
    prompt = write_prompt(
        round_dir,
        "summary-only.txt",
        "msa_start summary-only --goal fixture-goal --branch codex/fixture "
        "--continue-of previous-code",
    )

    result = status.analyze_prompt(prompt, scratch)

    assert result["status"] == "OUTPUT_PRESENT"
    assert result["invocations"][0]["output_folders"][0]["status"] == "PASS"
    assert result["evidence_status"] == "UNKNOWN"
    assert "no verification.json acceptance was validated" in result["evidence"][0]["reasons"][0]


def _passing_acceptance() -> dict[str, Any]:
    return {
        "focused_pytest_final": {"exit": 0, "passed": 3, "failed": 0},
        "pyright": {"exit": 0, "errors": 0},
        "ruff_check": {"exit": 0},
        "ruff_format_check": {"exit": 0},
        "git_diff_check": {"exit": 0},
    }


def _private_helper(name: str) -> Any:
    return getattr(status, name)


@pytest.mark.parametrize(
    ("check", "require_errors", "expected"),
    [
        ({"exit": False, "result": "4 passed"}, False, None),
        ({"exit": 0.0, "result": "4 passed"}, False, None),
        ({"exit": "0", "result": "4 passed"}, False, None),
        ({"result": "4 passed"}, False, None),
        ({"exit": None, "result": "4 passed"}, False, None),
        ({"exit": 0, "passed": True, "failed": 0}, False, None),
        ({"exit": 0, "passed": 0, "failed": 0}, False, None),
        ({"exit": 0, "passed": 4, "failed": -1}, False, None),
        ({"exit": 0, "passed": 4, "failed": 0, "skipped": -1}, False, None),
        ({"exit": 0, "passed": 4, "failed": 0, "skipped": True}, False, None),
        ({"exit": 0, "passed": 4, "failed": 0, "skipped": None}, False, None),
        ({"exit": 0, "passed": 4, "failed": 0, "skipped": 0}, False, True),
        ({"exit": 0, "passed": 4, "failed": 1}, False, False),
        ({"exit": 1, "result": "4 passed"}, False, False),
        ({"exit": 0, "errors": True}, False, None),
        ({"exit": 0, "errors": 1}, False, False),
        ({"exit": 0, "errors": 0}, True, True),
        ({"exit": 0}, True, None),
        ({"exit": 0, "final_exit": 1}, False, False),
    ],
)
def test_check_exit_rejects_invalid_types_and_textual_pass(
    check: dict[str, Any], require_errors: bool, expected: bool | None
) -> None:
    check_exit = _private_helper("_check_exit")
    assert check_exit(check, require_errors=require_errors) is expected


def test_acceptance_requires_typed_pytest_counts_and_unique_final_result() -> None:
    acceptance_status = _private_helper("_acceptance_status")
    passing = _passing_acceptance()
    passing["focused_pytest_final"] = {"exit": 0, "passed": True, "failed": 0}
    assert acceptance_status({"acceptance": passing})[0] == "UNKNOWN"
    passing["focused_pytest_final"] = {"exit": 0, "passed": 3, "failed": 0}
    passing["focused_pytest_first"] = {"exit": 1, "passed": 2, "failed": 1}
    assert acceptance_status({"acceptance": passing})[0] == "PASS"

    passing["focused_pytest_final_retry"] = {"exit": 1, "passed": 0, "failed": 1}
    assert acceptance_status({"acceptance": passing})[0] == "UNKNOWN"


@pytest.mark.parametrize(
    ("check", "expected"),
    [
        ({"exit": 1}, "FAIL"),
        ({"exit": 0, "failed": 1}, "FAIL"),
        ({"exit": 0, "errors": 1}, "FAIL"),
        ({"exit": 0, "failed": 0}, "UNKNOWN"),
        ({"exit": 0, "passed": 3}, "UNKNOWN"),
        ({"exit": 0, "passed": 3, "failed": 0, "skipped": True}, "UNKNOWN"),
    ],
)
def test_explicit_pytest_failure_precedes_missing_counts(
    check: dict[str, Any], expected: str
) -> None:
    acceptance_status = _private_helper("_acceptance_status")
    payload = {"acceptance": _passing_acceptance()}
    payload["acceptance"]["focused_pytest_final"] = check

    if expected == "FAIL":
        legacy_verdict = (
            None
            if not {"passed", "failed"}.issubset(check)
            else _private_helper("_check_exit")(check)
        )
        assert legacy_verdict is None
        assert acceptance_status(payload) == (
            "FAIL",
            ["acceptance check failed: focused_pytest"],
        )
    else:
        assert acceptance_status(payload)[0] == expected


def test_verification_rejects_duplicate_json_keys(tmp_path: Path) -> None:
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("fixture prompt\n", encoding="utf-8")
    artifact = tmp_path / "verification.json"
    prompt_hash = hashlib.sha256(prompt.read_bytes()).hexdigest()
    artifact.write_text(
        '{"task_code":"duplicate-json","prompt_sha256":"'
        + prompt_hash
        + '","acceptance":{"pyright":{"exit":1,"exit":0}}}',
        encoding="utf-8",
    )

    verification_evidence = _private_helper("_verification_evidence")
    result = verification_evidence(artifact, "duplicate-json", prompt.read_bytes())

    assert result["evidence_status"] == "UNKNOWN"
    assert any("duplicate JSON key" in reason for reason in result["reasons"])


def test_complete_verification_requires_matching_identity_hash_and_acceptance(
    tmp_path: Path,
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    add_owner(scratch, "20261216", "verified")
    output = add_output(scratch, "verified", "20261216", "PASS")
    prompt = write_prompt(
        round_dir,
        "verified.txt",
        "msa_start verified --goal fixture-goal --branch codex/fixture --continue-of previous-code",
    )
    verification = {
        "task_code": "verified",
        "prompt_sha256": hashlib.sha256(prompt.read_bytes()).hexdigest(),
        "status": "COMPLETED_LOCAL_CANDIDATE",
        "acceptance": _passing_acceptance(),
    }
    (output / "verification.json").write_text(json.dumps(verification), encoding="utf-8")

    result = status.analyze_prompt(prompt, scratch)

    assert result["claim_status"] == "CLAIMED"
    assert result["evidence_status"] == "PASS"
    assert result["evidence"][0]["acceptance_status"] == "PASS"


def test_diagnostic_gaps_are_opt_in_and_name_missing_local_evidence(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    output = add_output(scratch, "ci-green", "20261216", "CI_GREEN")
    prompt = write_prompt(
        round_dir,
        "ci-green.txt",
        "msa_start ci-green --goal fixture-goal --branch codex/ci-green "
        "--continue-of previous-code",
    )
    (output / "verification.json").write_text(
        json.dumps({"status": "CI_GREEN", "ci": {"state": "SUCCESS"}}),
        encoding="utf-8",
    )

    default_result = status.analyze_prompt(prompt, scratch)
    diagnostic_result = status.analyze_prompt(prompt, scratch, include_diagnostic_gaps=True)
    evidence = diagnostic_result["evidence"][0]

    assert default_result["evidence_status"] == "UNKNOWN"
    assert "diagnostic_gaps" not in default_result["evidence"][0]
    assert evidence["diagnostic_gaps"]["task_identity"]["status"] == "MISSING"
    assert evidence["diagnostic_gaps"]["prompt_sha256"]["status"] == "MISSING_OR_INVALID"
    assert evidence["diagnostic_gaps"]["focused_pytest"]["selected_field"] is None
    acceptance_gaps = evidence["diagnostic_gaps"]["acceptance"]["missing_fields"]
    assert "acceptance.focused_pytest_final.exit" in acceptance_gaps
    assert "acceptance.focused_pytest_final.skipped" in acceptance_gaps


def test_diagnostic_gaps_are_available_in_json_output_only_when_requested(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    output = add_output(scratch, "json-gaps", "20261216", "CI_GREEN")
    prompt = write_prompt(round_dir, "json-gaps.txt", "msa_start json-gaps --goal g")
    (output / "verification.json").write_text('{"status":"CI_GREEN"}', encoding="utf-8")

    exit_code = status.main([str(prompt), "--json", "--diagnostic-gaps"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload[0]["evidence"][0]["diagnostic_gaps"]["task_identity"]["status"] == "MISSING"
    with pytest.raises(SystemExit):
        status.main([str(prompt), "--diagnostic-gaps"])


def test_diagnostic_gaps_report_wrong_prompt_hash_and_conflicting_identity(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    output = add_output(scratch, "identity-conflict", "20261216", "PRESENT")
    prompt = write_prompt(
        round_dir,
        "identity-conflict.txt",
        "msa_start identity-conflict --goal fixture-goal --branch codex/identity",
    )
    (output / "verification.json").write_text(
        json.dumps(
            {
                "task_code": "some-other-task",
                "task_id": "identity-conflict",
                "prompt_sha256": "0" * 64,
                "acceptance": {},
            }
        ),
        encoding="utf-8",
    )

    evidence = status.analyze_prompt(prompt, scratch, include_diagnostic_gaps=True)["evidence"][0]

    assert evidence["evidence_status"] == "AMBIGUOUS"
    assert evidence["diagnostic_gaps"]["task_identity"]["status"] == "CONFLICT"
    assert evidence["diagnostic_gaps"]["task_identity"]["conflicting_fields"] == ["task_code"]
    assert evidence["diagnostic_gaps"]["prompt_sha256"]["status"] == "CONFLICT"
    assert evidence["diagnostic_gaps"]["prompt_sha256"]["conflicting_fields"] == ["prompt_sha256"]


def test_diagnostic_gaps_select_unique_final_after_historical_failure(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    add_owner(scratch, "20261216", "historical-retry")
    output = add_output(scratch, "historical-retry", "20261216", "COMPLETED")
    prompt = write_prompt(
        round_dir,
        "historical-retry.txt",
        "msa_start historical-retry --goal fixture-goal --branch codex/retry "
        "--continue-of previous-code",
    )
    acceptance = _passing_acceptance()
    acceptance["focused_pytest_first"] = {"exit": 1, "passed": 2, "failed": 1, "skipped": 0}
    acceptance["focused_pytest_final"] = {"exit": 0, "passed": 3, "failed": 0}
    (output / "verification.json").write_text(
        json.dumps(
            {
                "task_code": "historical-retry",
                "prompt_sha256": hashlib.sha256(prompt.read_bytes()).hexdigest(),
                "acceptance": acceptance,
            }
        ),
        encoding="utf-8",
    )

    evidence = status.analyze_prompt(prompt, scratch, include_diagnostic_gaps=True)["evidence"][0]

    assert evidence["acceptance_status"] == "PASS"
    focused_gaps = evidence["diagnostic_gaps"]["focused_pytest"]
    assert focused_gaps["selected_field"] == "focused_pytest_final"
    assert evidence["diagnostic_gaps"]["focused_pytest"]["skipped_recorded"] is False
    assert "acceptance.focused_pytest_final.skipped" in focused_gaps["missing_fields"]


def test_exact_data_claim_with_empty_output_is_claimed_but_not_accepted(tmp_path: Path) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    code = "empty-data"
    output_root = scratch / f"{code}-20261216"
    add_data_owner(scratch, "20261216", code, output_root)
    prompt = write_prompt(
        round_dir,
        "empty-data.txt",
        f"msa_start {code} --goal fixture-goal --output-root {output_root}",
    )

    result = status.analyze_prompt(prompt, scratch)

    assert result["claim_status"] == "CLAIMED"
    assert result["status"] == "CLAIMED_NO_OUTPUT"
    assert result["evidence_status"] == "UNKNOWN"


def test_failed_verification_acceptance_is_separate_from_unknown_scope(
    tmp_path: Path,
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    output = add_output(scratch, "failed-check", "20261216", "PASS")
    prompt = write_prompt(
        round_dir,
        "failed-check.txt",
        "msa_start failed-check --goal fixture-goal --branch codex/fixture "
        "--continue-of previous-code",
    )
    acceptance = _passing_acceptance()
    acceptance["focused_pytest_final"] = {"exit": 1, "passed": 2, "failed": 1}
    verification = {
        "task_code": "failed-check",
        "prompt_sha256": hashlib.sha256(prompt.read_bytes()).hexdigest(),
        "acceptance": acceptance,
    }
    (output / "verification.json").write_text(json.dumps(verification), encoding="utf-8")

    result = status.analyze_prompt(prompt, scratch)

    assert result["evidence_status"] == "FAIL"
    assert result["evidence"][0]["artifact_status"] == "PRESENT"


@pytest.mark.parametrize(
    ("name", "payload", "expected"),
    [
        (
            "status-only",
            {"task_id": "old-format", "status": "COMPLETED"},
            "UNKNOWN",
        ),
        (
            "no-prompt-hash",
            {"task_code": "old-format", "acceptance": _passing_acceptance()},
            "UNKNOWN",
        ),
        (
            "no-acceptance",
            {"task_code": "old-format", "prompt_sha256": "{prompt_hash}"},
            "UNKNOWN",
        ),
        (
            "conflicting-task-id",
            {
                "task_id": "old-format-from-another-task",
                "prompt_sha256": "{prompt_hash}",
                "acceptance": _passing_acceptance(),
            },
            "AMBIGUOUS",
        ),
    ],
)
def test_four_legacy_verification_shapes_remain_unknown_or_ambiguous(
    tmp_path: Path, name: str, payload: dict[str, Any], expected: str
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    output = add_output(scratch, "old-format", "20261216", "PASS")
    prompt = write_prompt(
        round_dir,
        f"{name}.txt",
        "msa_start old-format --goal fixture-goal --branch codex/fixture "
        "--continue-of previous-code",
    )
    data = dict(payload)
    if "prompt_sha256" in data:
        data["prompt_sha256"] = data["prompt_sha256"].replace(
            "{prompt_hash}", hashlib.sha256(prompt.read_bytes()).hexdigest()
        )
    (output / "verification.json").write_text(json.dumps(data), encoding="utf-8")

    result = status.analyze_prompt(prompt, scratch)

    assert result["evidence_status"] == expected


def test_explicit_evidence_is_pinned_and_unknown_scope_is_not_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    scratch, round_dir = scratch_tree(tmp_path)
    prompt = write_prompt(round_dir, "impact.txt", "msa_start impact-code --goal g")
    artifact = scratch / "impact" / "impact.json"
    artifact.parent.mkdir()
    content = b'{"status":"UNKNOWN_SCOPE"}'
    artifact.write_bytes(content)
    digest = hashlib.sha256(content).hexdigest()

    exit_code = status.main(
        [
            str(prompt),
            "--evidence",
            f"impact-code={artifact}",
            "--evidence-sha256",
            f"impact-code={digest}",
            "--compact",
        ]
    )
    compact = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert set(compact[0]) == {"code", "claim", "evidence", "completion", "reason"}
    assert compact[0]["completion"]["status"] == "NOT_FINISHED"
    assert compact[0]["code"] == "impact-code"
    assert compact[0]["evidence"]["status"] == "UNKNOWN"
    assert compact[0]["evidence"]["items"][0]["artifact_status"] == "UNKNOWN_SCOPE"
    assert "no matching task identity" in compact[0]["reason"][-1]


def test_evidence_rejects_duplicate_keys_and_hash_drift(tmp_path: Path) -> None:
    scratch, _ = scratch_tree(tmp_path)
    artifact = scratch / "artifact.json"
    artifact.write_text("{}", encoding="utf-8")
    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()

    with pytest.raises(ValueError, match="duplicate --evidence key"):
        status.parse_evidence_bindings(
            [f"code={artifact}", f"code={artifact}"], [f"code={digest}"], scratch
        )
    with pytest.raises(ValueError, match="SHA-256 drift"):
        status.parse_evidence_bindings([f"code={artifact}"], [f"code={'0' * 64}"], scratch)


def test_evidence_rejects_symlink_targets(tmp_path: Path) -> None:
    scratch, _ = scratch_tree(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    link = scratch / "linked.json"
    link.symlink_to(outside)
    digest = hashlib.sha256(outside.read_bytes()).hexdigest()

    with pytest.raises(ValueError, match="symlink"):
        status.parse_evidence_bindings([f"code={link}"], [f"code={digest}"], scratch)
