from __future__ import annotations

import json
import re
import subprocess
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

TOOL =Path(__file__).parents[2] / "tools" / "msa_topic_claim.py"


def run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(TOOL), "--root", str(root), *args],
        capture_output=True,
        check=False,
        text=True,
    )


def add_execution(
    guard_root: Path,
    code: str,
    goal: str,
    *,
    outcome: str | None = None,
    owner_text: str | None = None,
    include_owner: bool = True,
) -> Path:
    directory = guard_root / "run-guard-20261226" / code
    directory.mkdir(parents=True)
    normalized_goal = re.sub(
        r"[^a-z0-9]+", "-", unicodedata.normalize("NFKC", goal).casefold()
    ).strip("-")
    if include_owner:
        text = owner_text or json.dumps(
            {
                "code": code,
                "created_at": datetime(2026, 12, 26, 12, tzinfo=UTC).isoformat(),
                "goal": normalized_goal,
                "goal_normalized": normalized_goal,
                "goal_raw": goal,
            }
        )
        (directory / "owner.json").write_text(text, encoding="utf-8")
    if outcome is not None:
        (directory / "DONE").write_text(
            json.dumps({"code": code, "outcome": outcome}), encoding="utf-8"
        )
    return directory


def claim_topic(root: Path, code: str, goal: str, recipient: str = "Owner") -> None:
    claimed = run(root, "claim", "--claimant", "A", f"{code}|{recipient}|{goal}")
    assert claimed.returncode == 0


def list_topics(root: Path, guard_root: Path) -> subprocess.CompletedProcess[str]:
    return run(root, "--run-guard-root", str(guard_root), "list")


def test_duplicate_code_and_normalized_goal_block(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    first = run(root, "claim", "--claimant", "A", "ABC|Owner|Move 47 items into replay")
    second = run(root, "claim", "--claimant", "B", "abc|Other|A different target")
    third = run(root, "claim", "--claimant", "B", "XYZ|Owner|move 47 ITEMS into replay")
    assert first.returncode == 0
    assert second.returncode == 2 and "owner=A" in second.stdout
    assert third.returncode == 2 and "owner=A" in third.stdout


def test_similar_goal_warns_and_release_is_owner_only(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    run(root, "claim", "--claimant", "A", "ONE|P1|Finish exact replay test")
    similar = run(root, "claim", "--claimant", "B", "TWO|P2|Finish exact replay tests")
    listed = list_topics(root, tmp_path)
    denied = run(root, "release", "--claimant", "B", "ONE")
    released = run(root, "release", "--claimant", "A", "ONE")
    assert similar.returncode == 0 and "WARNING=similar-goal" in similar.stdout
    assert "overlap=ONE" in listed.stdout
    assert denied.returncode == 2 and "DENIED" in denied.stdout
    assert released.returncode == 0


def test_expired_claim_is_reclaimable_and_corrupt_json_ignored(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    run(root, "claim", "--claimant", "A", "OLD|P1|A distinct task")
    path = next(root.glob("*.json"))
    data = json.loads(path.read_text())
    data["events"][0]["time"] = (datetime(2025, 1, 1, tzinfo=UTC) - timedelta(hours=25)).isoformat()
    path.write_text(json.dumps(data))
    (root / "partial.json").write_text('{"events": [')
    new = run(root, "claim", "--claimant", "B", "OLD|P1|A distinct task")
    assert new.returncode == 0 and "CLAIMED" in new.stdout
    assert len(json.loads(path.read_text())["events"]) == 2


def test_list_reports_run_guard_state(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "ONE", "A distinct topic")
    guard = add_execution(tmp_path, "ONE", "A distinct topic")
    listed = list_topics(root, tmp_path)
    assert "run=進行中" in listed.stdout
    (guard / "DONE").write_text(json.dumps({"code": "ONE", "outcome": "COMPLETED"}))
    finished = list_topics(root, tmp_path)
    assert "run=已完成" in finished.stdout


def test_list_matches_uppercase_exact_code_case_insensitively(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "lgt2", "refresh clock")
    add_execution(tmp_path, "LGT2", "refresh clock", outcome="COMPLETED")

    listed = list_topics(root, tmp_path)

    assert "run=已完成" in listed.stdout


def test_list_reconciles_one_dated_full_code_with_same_goal(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "WTP4", "refresh exact topic identity")
    add_execution(
        tmp_path,
        "WTP4_20261226_R1",
        "refresh exact topic identity",
        outcome="COMPLETED",
    )

    listed = list_topics(root, tmp_path)

    assert "run=已完成" in listed.stdout


def test_list_does_not_match_wtp40_as_wtp4(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "WTP4", "refresh exact topic identity")
    add_execution(
        tmp_path,
        "WTP40_20261226_R1",
        "refresh exact topic identity",
        outcome="COMPLETED",
    )

    listed = list_topics(root, tmp_path)

    assert "run=沒登記" in listed.stdout


def test_list_requires_same_goal_for_dated_code_reconciliation(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "WTP4", "refresh exact topic identity")
    add_execution(
        tmp_path,
        "WTP4_20261226_R1",
        "a different topic identity",
        outcome="COMPLETED",
    )

    listed = list_topics(root, tmp_path)

    assert "run=unknown" in listed.stdout
    assert "run=已完成" not in listed.stdout


def test_list_marks_multiple_dated_candidates_ambiguous(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "WTP4", "refresh exact topic identity")
    add_execution(tmp_path, "WTP4_20261225_R1", "refresh exact topic identity")
    add_execution(
        tmp_path,
        "WTP4_20261226_R1",
        "refresh exact topic identity",
        outcome="COMPLETED",
    )

    listed = list_topics(root, tmp_path)

    assert "run=unknown" in listed.stdout


def test_list_prefers_exact_code_over_a_dated_alias(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "WTP4", "refresh exact topic identity")
    add_execution(tmp_path, "WTP4", "refresh exact topic identity")
    add_execution(
        tmp_path,
        "WTP4_20261226_R1",
        "refresh exact topic identity",
        outcome="COMPLETED",
    )

    listed = list_topics(root, tmp_path)

    assert "run=進行中" in listed.stdout
    assert "run=已完成" not in listed.stdout


def test_partial_done_marker_is_not_full_success(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "TWO", "a distinct topic")
    add_execution(tmp_path, "TWO", "a distinct topic", outcome="PARTIAL")

    listed = list_topics(root, tmp_path)

    assert "run=部分完成" in listed.stdout
    assert "run=已完成" not in listed.stdout


def test_corrupt_or_missing_owner_and_done_data_is_unknown(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "BADOWNER", "inspect blue ocean", "P1")
    claim_topic(root, "BADDONE", "compile silver tunnel", "P2")
    claim_topic(root, "MISSING", "archive quartz garden", "P3")
    add_execution(
        tmp_path,
        "BADOWNER",
        "inspect blue ocean",
        owner_text='{"code":',
    )
    bad_done = add_execution(tmp_path, "BADDONE", "compile silver tunnel")
    (bad_done / "DONE").write_text("{", encoding="utf-8")
    add_execution(tmp_path, "MISSING", "archive quartz garden", include_owner=False)

    listed = list_topics(root, tmp_path)

    assert listed.stdout.count("run=unknown") == 3


def test_list_normalizes_goal_case_spaces_underscores_and_hyphens_like_guard(
    tmp_path: Path,
) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "TCC3", "Align   Raw_Goal-format")
    add_execution(
        tmp_path,
        "TCC3",
        "align raw-goal format",
        outcome="COMPLETED",
    )

    listed = list_topics(root, tmp_path)

    assert "run=已完成" in listed.stdout


def test_list_marks_conflicting_canonical_and_raw_goal_unknown(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "TCC3", "align exact normalized goal")
    owner = json.dumps(
        {
            "code": "TCC3",
            "goal_normalized": "different-goal",
            "goal_raw": "align exact normalized goal",
        }
    )
    add_execution(tmp_path, "TCC3", "align exact normalized goal", owner_text=owner)

    listed = list_topics(root, tmp_path)

    assert "run=unknown" in listed.stdout
    assert "run=已完成" not in listed.stdout


def test_list_dated_alias_uses_canonical_goal_and_rejects_invalid_date(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "TCC3", "Normalize Raw_goal fields")
    add_execution(
        tmp_path,
        "TCC3_20261226_R2",
        "normalize raw-goal fields",
        outcome="COMPLETED",
    )

    listed = list_topics(root, tmp_path)

    assert "run=已完成" in listed.stdout

    other_root = tmp_path / "other"
    claim_topic(other_root, "TCC3", "Normalize Raw_goal fields")
    add_execution(
        other_root,
        "TCC3_20261340_R2",
        "normalize raw-goal fields",
        outcome="COMPLETED",
    )
    invalid = list_topics(other_root, other_root)

    assert "run=沒登記" in invalid.stdout


def test_list_dated_near_match_is_not_reconciled(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "TCC3", "same normalized target")
    add_execution(
        tmp_path,
        "TCC30_20261226_R1",
        "same normalized target",
        outcome="COMPLETED",
    )

    listed = list_topics(root, tmp_path)

    assert "run=沒登記" in listed.stdout


def test_list_reports_blocked_outcome_without_promoting_to_finished(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "TCC3", "blocked target")
    add_execution(tmp_path, "TCC3", "blocked target", outcome="BLOCKED")

    listed = list_topics(root, tmp_path)

    assert "run=卡住" in listed.stdout
    assert "run=已完成" not in listed.stdout


def test_slug_aliases_are_resolved_without_prefix_collision(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "FWD1-C2", "a differently worded continuation")
    add_execution(
        tmp_path,
        "fwd1-forecast-due-in-progress-report-c2",
        "canonical task",
        outcome="COMPLETED",
    )
    draft_dir = tmp_path / "next-round-20261228"
    draft_dir.mkdir()
    (draft_dir / "FWD1-C2.txt").write_text(
        "msa_start fwd1-forecast-due-in-progress-report-c2 --goal canonical-task\n",
        encoding="utf-8",
    )
    listed = run(
        root, "--draft-root", str(tmp_path), "--run-guard-root", str(tmp_path), "list"
    )
    assert "run=已完成 [fwd1-forecast-due-in-progress-report-c2]" in listed.stdout

    other_root = tmp_path / "claims-other"
    claim_topic(other_root, "FWD1", "refresh exact topic identity", "P2")
    other_guard = tmp_path / "other-guard"
    add_execution(
        other_guard, "FWD10-other-task", "refresh exact topic identity", outcome="COMPLETED"
    )
    listed = run(other_root, "--run-guard-root", str(other_guard), "list")
    assert "run=沒登記" in listed.stdout


def test_draft_code_is_read_as_data_and_open_lists_only_unregistered(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "SPL3", "planning topic")
    draft_root = tmp_path / "next-round-20261228"
    draft_root.mkdir()
    draft = draft_root / "SPL3.txt"
    draft.write_text(
        "Do not run this: msa_start spl1-large-unions-as-small-queue-c3 --goal different-goal\n",
        encoding="utf-8",
    )
    add_execution(
        tmp_path, "spl1-large-unions-as-small-queue-c3", "canonical goal", outcome="PARTIAL"
    )
    listed = run(root, "--draft-root", str(tmp_path), "--run-guard-root", str(tmp_path), "list")
    assert "run=部分完成 [spl1-large-unions-as-small-queue-c3]" in listed.stdout
    open_rows = run(
        root, "--draft-root", str(tmp_path), "--run-guard-root", str(tmp_path), "list", "--open"
    )
    assert "SPL3" not in open_rows.stdout


@pytest.mark.parametrize(
    "prose",
    [
        "開工 函式和 msa_start 放在同一段執行",
        "開工 函式和 msa_start 那一行放在同一段執行 --goal 必填",
        "續接時不重跑 msa_start again",
        "結束時執行 msa_start --finish other-task-code --result 1 --goal x",
        "範例 msa_start other-task-code --goal other-goal",
        "msa_start cvr1-first-clone --goal first-clone --check-only",
    ],
)
def test_prose_about_msa_start_does_not_hide_the_start_command(
    tmp_path: Path, prose: str
) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "cvr1-first-clone", "first clone")
    drafts = tmp_path / "next-round-20261228"
    drafts.mkdir()
    (drafts / "cvr1-first-clone.txt").write_text(
        f"/fable-method\n{prose}\nmsa_start() (\n)\n"
        "msa_start cvr1-first-clone --branch v2/cvr1 --goal first-clone\n",
        encoding="utf-8",
    )
    options = ("--draft-root", str(tmp_path), "--run-guard-root", str(tmp_path), "list")
    assert "cvr1-first-clone" in run(root, *options, "--open").stdout

    add_execution(tmp_path, "cvr1-first-clone", "first clone", outcome="PARTIAL")
    assert "run=部分完成 [cvr1-first-clone]" in run(root, *options).stdout
    assert "cvr1-first-clone" not in run(root, *options, "--open").stdout


def test_irf1_c2b_draft_alias_and_bfc1_exact_alias(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "IRF1-C2B", "claim wording differs", "P1")
    claim_topic(root, "BFC1", "another claim wording", "P2")
    drafts = tmp_path / "next-round-20261228"
    drafts.mkdir()
    (drafts / "IRF1-C2B.txt").write_text(
        "msa_start irf1-import-reads-formal-fewer-times-c2 --goal canonical\n", encoding="utf-8"
    )
    (drafts / "BFC1.txt").write_text(
        "msa_start bfc1-formal-cache-fix --goal canonical\n", encoding="utf-8"
    )
    add_execution(
        tmp_path,
        "irf1-import-reads-formal-fewer-times-c2",
        "owner wording",
        outcome="COMPLETED",
    )
    add_execution(tmp_path, "bfc1-formal-cache-fix", "owner wording")
    listed = run(root, "--draft-root", str(tmp_path), "--run-guard-root", str(tmp_path), "list")
    assert "run=已完成 [irf1-import-reads-formal-fewer-times-c2]" in listed.stdout
    assert "run=進行中 [bfc1-formal-cache-fix]" in listed.stdout


def test_multiple_slug_candidates_are_unknown_with_candidates(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "YTA1", "different claim text")
    add_execution(tmp_path, "yta1-one-task", "one", outcome="COMPLETED")
    add_execution(tmp_path, "yta1-another-task", "two")
    listed = run(root, "--run-guard-root", str(tmp_path), "list")
    assert "run=unknown [yta1-another-task,yta1-one-task]" in listed.stdout


def test_list_open_includes_draft_path_and_missing_draft_is_safe(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    claim_topic(root, "OPEN1", "new distinct topic")
    drafts = tmp_path / "next-round-20261228"
    drafts.mkdir()
    path = drafts / "OPEN1.md"
    path.write_text("No command here.\n", encoding="utf-8")
    opened = run(
        root,
        "--draft-root",
        str(tmp_path),
        "--run-guard-root",
        str(tmp_path),
        "list",
        "--open",
    )
    assert "OPEN1" in opened.stdout and str(path) in opened.stdout
    path.unlink()
    missing = run(
        root,
        "--draft-root",
        str(tmp_path),
        "--run-guard-root",
        str(tmp_path),
        "list",
        "--open",
    )
    assert "OPEN1" in missing.stdout and "draft_path=none" in missing.stdout


def test_hyphenated_and_chinese_goals_are_compared_as_words(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    first = run(root, "claim", "--claimant", "A", "ONE|P1|same-tool-files-check-repeatedly")
    # Keep the old three-field positional API and show a warning for a close target.
    second = run(root, "claim", "--claimant", "B", "TWO|P2|same-tool-files-check-repeated")
    chinese = run(root, "claim", "--claimant", "C", "THREE|P3|中文認領重複題目檢查")
    chinese_similar = run(root, "claim", "--claimant", "D", "FOUR|P4|中文認領重複題目確認")
    assert first.returncode == 0
    assert second.returncode == 0 and "WARNING=similar-goal" in second.stdout
    assert chinese.returncode == 0
    assert chinese_similar.returncode == 0 and "WARNING=similar-goal" in chinese_similar.stdout


def test_same_continued_from_is_atomic_and_confirmation_is_recorded(tmp_path: Path) -> None:
    root = tmp_path / "claims"

    def do_claim(code: str) -> subprocess.CompletedProcess[str]:
        return run(
            root,
            "claim",
            "--claimant",
            code,
            "--continues",
            "PARENT-1",
            f"{code}|Owner {code}|different task target {code}",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(do_claim, ("A", "B")))
    assert sorted(result.returncode for result in results) == [0, 4]
    assert any("BLOCKED_FIELD code=" in result.stdout for result in results)
    blocked = next(result for result in results if result.returncode == 4)
    confirmed = run(
        root,
        "claim",
        "--claimant",
        "C",
        "--continues",
        "PARENT-1",
        "--confirm-distinct",
        "The goal and deliverable are different",
        "C|Owner C|different task target C",
    )
    assert confirmed.returncode == 0
    assert (
        "claimant=" in blocked.stdout
        and "time=" in blocked.stdout
        and "draft=" in blocked.stdout
    )
    record = next(
        json.loads(path.read_text()) for path in root.glob("*.json") if "C" in path.read_text()
    )
    assert record["events"][-1]["confirm_distinct"] == "The goal and deliverable are different"


def test_pr_continuation_fields_and_touch_overlap_from_draft(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    drafts = tmp_path / "drafts"
    drafts.mkdir()
    (drafts / "one.md").write_text(
        "msa_start ABC --continue-of PARENT9 --pr 42 --goal alpha-beta-tool-work\n",
        encoding="utf-8",
    )
    first = run(
        root,
        "--draft-root",
        str(drafts),
        "claim",
        "--claimant",
        "A",
        "--draft",
        "one.md",
        "--touches",
        "tools/one.py",
        "A|Owner A|alpha-beta-tool-work",
    )
    blocked_pr = run(root, "claim", "--claimant", "B", "--pr", "42", "B|Owner B|different target")
    blocked_parent = run(
        root, "claim", "--claimant", "C", "--continues", "PARENT9", "C|Owner C|another target"
    )
    assert first.returncode == 0
    assert blocked_pr.returncode == 4 and "code=A" in blocked_pr.stdout
    assert blocked_parent.returncode == 4 and "code=A" in blocked_parent.stdout
    touch = run(
        root,
        "claim",
        "--claimant",
        "D",
        "--touches",
        "tools/one.py",
        "D|Owner D|unrelated",
    )
    assert touch.returncode == 0 and "WARNING=overlap:A" in touch.stdout


def test_run_guard_active_done_and_corrupt_registry_claim_behavior(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    guard = tmp_path / "run-guard-20261229"
    guard.mkdir()
    add_execution(tmp_path, "ACTIVE", "same tool queue work")
    blocked = run(
        root,
        "--run-guard-root",
        str(tmp_path),
        "claim",
        "--claimant",
        "B",
        "--pr",
        "73",
        "B|Owner B|new target",
    )
    assert blocked.returncode == 0

    (guard / "BROKEN").mkdir()
    (guard / "BROKEN" / "owner.json").write_text("{", encoding="utf-8")
    tolerant = run(
        root,
        "--run-guard-root",
        str(tmp_path),
        "claim",
        "--claimant",
        "C",
        "--continues",
        "SOME-PARENT",
        "C|Owner C|a totally separate task",
    )
    assert tolerant.returncode == 0 and "WARNING=" in tolerant.stderr


def test_closed_predecessor_and_different_goal_same_touch_are_not_blocked(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    guard = tmp_path / "guards"
    add_execution(guard, "PARENT", "parent task", outcome="COMPLETED")
    first = run(
        root,
        "claim",
        "--claimant",
        "A",
        "--touches",
        "tools/shared.py",
        "A|Owner A|fresh target alpha",
    )
    second = run(
        root,
        "--run-guard-root",
        str(guard),
        "claim",
        "--claimant",
        "B",
        "--continues",
        "PARENT",
        "--touches",
        "tools/shared.py",
        "B|Owner B|fresh unrelated target omega",
    )
    assert first.returncode == 0
    assert second.returncode == 0 and "WARNING=overlap:A" in second.stdout


def test_claims_warn_for_same_compound_and_block_explicit_predecessor(tmp_path: Path) -> None:
    root = tmp_path / "claims"
    first = run(
        root,
        "claim",
        "--claimant",
        "A",
        "A|Owner A|import-queue-finishes-after-main-advances",
    )
    same_subject = run(
        root,
        "claim",
        "--claimant",
        "B",
        "B|Owner B|import-queue-stops-only-on-code-change",
    )
    predecessor = run(
        root,
        "claim",
        "--claimant",
        "C",
        "C|接續 PGS2 另一個頁面檢查|separate audit target",
    )
    same_predecessor = run(
        root,
        "claim",
        "--claimant",
        "D",
        "D|接續 PGS2 全部頁面反向檢查|a different goal string",
    )
    assert first.returncode == 0
    assert same_subject.returncode == 0 and "WARNING=overlap:A" in same_subject.stdout
    assert predecessor.returncode == 0
    assert same_predecessor.returncode == 4 and "code=C" in same_predecessor.stdout
