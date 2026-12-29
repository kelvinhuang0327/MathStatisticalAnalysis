from __future__ import annotations

import json
import re
import subprocess
import sys
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path

TOOL = Path(__file__).parents[2] / "tools" / "msa_topic_claim.py"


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
    denied = run(root, "release", "--claimant", "B", "ONE")
    released = run(root, "release", "--claimant", "A", "ONE")
    assert similar.returncode == 0 and "WARNING=similar-goal" in similar.stdout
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
