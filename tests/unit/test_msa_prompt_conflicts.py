from __future__ import annotations

# ruff: noqa: RUF001  (Traditional Chinese controls use full-width punctuation)
from pathlib import Path

import pytest
from tools.msa_prompt_conflicts import main, scan_text


@pytest.mark.parametrize(
    ("text", "rule"),
    [
        ("開一張 base main 的 Draft PR。", "unconditional_draft"),
        ("Create every PR as Draft.", "unconditional_draft"),
        ("把 Owner 已設為 Ready 的 PR 改回 Draft。", "revert_owner_pr_state"),
        ("gh pr ready 725 --undo", "revert_owner_pr_state"),
        ("批次修改其他對話的 PR 狀態。", "bulk_other_pr_mutation"),
        ("Bulk update other people's PRs.", "bulk_other_pr_mutation"),
    ],
)
def test_actionable_instructions_are_reported(text: str, rule: str) -> None:
    result = scan_text("prompt.txt", text)
    assert len(result.findings) == 1
    assert result.findings[0].rule == rule
    assert result.findings[0].certainty == "ACTIONABLE"
    assert "可能要求" in result.findings[0].reason


@pytest.mark.parametrize(
    "text",
    [
        "不要把 Owner 設為 Ready 的 PR 改回 Draft。",
        "禁止批次修改其他人的 PR。",
        "舊版曾要求開一張 base main 的 Draft PR。",
        "範例：把 Owner 已設為 Ready 的 PR 改回 Draft。",
        "引用『批次修改其他 PR』只是歷史例句。",
        "只有改成功率或排行且真實資料驗收未過的 PR 保持 Draft。",
        "純資料任務不開 PR，交付暫存資料和驗收結果。",
        "所有聚焦測試通過後才可開 Ready PR。",
    ],
)
def test_prohibited_historical_and_legal_controls_are_not_flagged(text: str) -> None:
    assert scan_text("prompt.txt", text).findings == ()


def test_incomplete_conditional_is_marked_for_review_not_as_an_event() -> None:
    finding = scan_text("prompt.txt", "如果驗收未完成，PR 保持 Draft。\n").findings[0]
    assert finding.rule == "unconditional_draft"
    assert finding.certainty == "REVIEW"
    assert finding.reason == "條件式 Draft 指示需對照目前規則確認"


def test_mid_task_stop_finish_without_resume_guidance_is_reported() -> None:
    text = "結束時（含中途停止）執行 msa_start --finish task --result 123。"
    findings = scan_text("prompt.txt", text).findings
    assert len(findings) == 1
    assert findings[0].rule == "incomplete_finish_after_stop_without_resume"


def test_automatic_resume_guidance_makes_incomplete_finish_safe() -> None:
    text = (
        "App 重啟或回合中斷後自動續接不算停止，接著做。"
        "結案時執行 msa_start --finish task --result 123。"
    )
    assert scan_text("prompt.txt", text).findings == ()


def test_multiple_clauses_report_only_the_actionable_clause() -> None:
    result = scan_text(
        "prompt.txt",
        "不要撤銷 Owner 的狀態；開一張 base main 的 Draft PR。\n",
    )
    assert [finding.rule for finding in result.findings] == ["unconditional_draft"]
    assert result.findings[0].line == 1


def test_multiline_instruction_reports_starting_line() -> None:
    result = scan_text("prompt.txt", "前言。\n開一張 base main 的\nDraft PR。\n")
    assert len(result.findings) == 1
    assert result.findings[0].line == 2


def test_quote_masking_preserves_line_numbers() -> None:
    result = scan_text(
        "prompt.txt",
        "『開一張 base main 的 Draft PR』是舊句。\n"
        "批次修改其他 PR。\n",
    )
    assert len(result.findings) == 1
    assert result.findings[0].rule == "bulk_other_pr_mutation"
    assert result.findings[0].line == 2


def test_two_distinct_actions_in_one_sentence_are_both_reported() -> None:
    result = scan_text(
        "prompt.txt",
        "開 Draft PR，並執行 gh pr ready 725 --undo。",
    )
    assert [finding.rule for finding in result.findings] == [
        "unconditional_draft",
        "revert_owner_pr_state",
    ]
    assert [finding.line for finding in result.findings] == [1, 1]


def test_bulleted_instruction_uses_its_own_line_number() -> None:
    result = scan_text("prompt.txt", "第一行是說明。\n- 開 Draft PR\n")
    assert len(result.findings) == 1
    assert result.findings[0].rule == "unconditional_draft"
    assert result.findings[0].line == 2


def test_legal_draft_condition_does_not_hide_following_bullet() -> None:
    result = scan_text(
        "prompt.txt",
        "只有改成功率或排行且真實資料驗收未過的 PR 保持 Draft\n"
        "- 開 Draft PR\n",
    )
    assert len(result.findings) == 1
    assert result.findings[0].rule == "unconditional_draft"
    assert result.findings[0].line == 2


def test_negated_action_does_not_hide_contradictory_following_action() -> None:
    result = scan_text("prompt.txt", "不要開 Draft PR，但每個 PR 都保持 Draft。")
    assert len(result.findings) == 1
    assert result.findings[0].rule == "unconditional_draft"
    assert result.findings[0].line == 1


def test_historical_legal_and_prohibited_instructions_stay_scoped() -> None:
    result = scan_text(
        "prompt.txt",
        "舊版曾要求開一張 base main 的 Draft PR。\n"
        "只有改成功率或排行且真實資料驗收未過的 PR 保持 Draft。\n"
        "禁止批次修改其他人的 PR。\n"
        "開 Draft PR。",
    )
    assert len(result.findings) == 1
    assert result.findings[0].rule == "unconditional_draft"
    assert result.findings[0].line == 4


def test_rule_names_lines_and_order_are_deterministic() -> None:
    text = "執行 gh pr ready 725 --undo，並開 Draft PR。\n- 批次修改其他 PR。"
    first = scan_text("prompt.txt", text)
    second = scan_text("prompt.txt", text)
    assert first.findings == second.findings
    assert [(finding.rule, finding.line) for finding in first.findings] == [
        ("revert_owner_pr_state", 1),
        ("unconditional_draft", 1),
        ("bulk_other_pr_mutation", 2),
    ]


def test_input_must_be_explicit_regular_txt_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("開一張 base main 的 Draft PR。\n", encoding="utf-8")
    assert main([str(prompt)]) == 0
    assert "找到 1 項" in capsys.readouterr().out

    assert main([str(tmp_path)]) == 2
    assert "一般檔案" in capsys.readouterr().err

    wrong_suffix = tmp_path / "prompt.md"
    wrong_suffix.write_text("text", encoding="utf-8")
    assert main([str(wrong_suffix)]) == 2
    assert ".txt" in capsys.readouterr().err


def test_symlink_is_rejected(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / "target.txt"
    target.write_text("開一張 base main 的 Draft PR。\n", encoding="utf-8")
    alias = tmp_path / "alias.txt"
    alias.symlink_to(target)
    assert main([str(alias)]) == 2
    assert "符號連結" in capsys.readouterr().err


def test_missing_input_is_reported_without_scanning_other_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([str(tmp_path / "missing.txt")]) == 2
    assert "無法讀取指定檔案" in capsys.readouterr().err


@pytest.mark.parametrize(
    "separator",
    [
        " && ",
        "; ",
        " \\\n  &&\n  ",
        "\t;\t",
    ],
)
def test_check_only_and_formal_claim_chained_in_one_shell_command(
    separator: str,
) -> None:
    text = (
        "執行以下命令：\n"
        "```bash\n"
        "msa_start arbitrary-item --goal goal-a --branch codex/a --check-only"
        f"{separator}"
        "msa_start arbitrary-item --goal goal-a --branch codex/a\n"
        "```\n"
    )
    finding = scan_text("prompt.txt", text).findings
    assert len(finding) == 1
    assert finding[0].rule == "same_shell_preview_claim_chain"
    assert finding[0].line == 3 + separator.count("\n")
    assert finding[0].certainty == "ACTIONABLE"


def test_separate_shell_blocks_and_unjoined_lines_are_not_chained() -> None:
    separate_blocks = (
        "Run only the preflight first.\n"
        "```bash\nmsa_start task-a --check-only\n```\n"
        "After it succeeds, claim separately.\n"
        "```bash\nmsa_start task-a\n```\n"
    )
    same_block_separate_lines = (
        "Run these separate commands:\n"
        "```bash\nmsa_start task-a --check-only\nmsa_start task-a\n```\n"
    )
    assert scan_text("prompt.txt", separate_blocks).findings == ()
    assert scan_text("prompt.txt", same_block_separate_lines).findings == ()


def test_task_and_goal_mismatch_in_a_chain_is_not_the_same_claim() -> None:
    text = (
        "Run this command:\n"
        "```bash\n"
        "msa_start task-a --goal goal-a --check-only && "
        "msa_start task-b --goal goal-b\n"
        "```\n"
    )
    assert scan_text("prompt.txt", text).findings == ()


def test_execution_context_survives_blank_line_before_shell_block() -> None:
    text = (
        "Run the following command.\n\n"
        "```bash\n"
        "msa_start task-a --check-only && msa_start task-a\n"
        "```\n"
    )
    findings = scan_text("prompt.txt", text).findings
    assert len(findings) == 1
    assert findings[0].certainty == "ACTIONABLE"
    assert findings[0].line == 4


def test_later_text_step_conflicts_with_prohibition_on_combining_modes() -> None:
    text = (
        "Do not combine the --check-only preview with the formal claim in one command.\n"
        "Then execute the command with --check-only and --claim.\n"
    )
    findings = scan_text("prompt.txt", text).findings
    assert len(findings) == 1
    assert findings[0].rule == "prohibited_preview_activation_conflict"
    assert findings[0].line == 2
    assert findings[0].certainty == "ACTIONABLE"


def test_later_concrete_command_conflict_is_actionable_when_requested() -> None:
    text = (
        "Do not combine the --dry-run preview with --apply in one command.\n"
        "Run the command below:\n"
        "```bash\n"
        "tool --dry-run --apply\n"
        "```\n"
    )
    findings = scan_text("prompt.txt", text).findings
    assert len(findings) == 1
    assert findings[0].rule == "prohibited_preview_activation_conflict"
    assert findings[0].line == 4
    assert findings[0].certainty == "ACTIONABLE"


def test_prohibition_history_quotes_and_unrequested_strings_are_not_actionable() -> None:
    pure_prohibition = "Do not combine the --dry-run preview and --apply in one command."
    historical = "Previously the prompt combined --dry-run and --apply despite the warning."
    quoted = 'The note said "Do not combine --dry-run and --apply; run both anyway."'
    unrequested = (
        "Do not combine the --dry-run preview with --apply in one command.\n"
        "```bash\n"
        "tool --dry-run --apply\n"
        "```\n"
    )
    assert scan_text("prompt.txt", pure_prohibition).findings == ()
    assert scan_text("prompt.txt", historical).findings == ()
    assert scan_text("prompt.txt", quoted).findings == ()
    result = scan_text("prompt.txt", unrequested).findings
    assert len(result) == 1
    assert result[0].certainty == "REVIEW"


def test_explicitly_unrequested_shell_command_is_review_not_actionable() -> None:
    text = (
        "Do not run the command below.\n"
        "```bash\n"
        "msa_start task-a --check-only && msa_start task-a\n"
        "```\n"
    )
    findings = scan_text("prompt.txt", text).findings
    assert len(findings) == 1
    assert findings[0].rule == "same_shell_preview_claim_chain"
    assert findings[0].certainty == "REVIEW"


def test_command_substitution_text_is_never_executed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    marker = tmp_path / "must-not-exist"
    prompt = tmp_path / "untrusted.txt"
    prompt.write_text(f"Example only: $(touch {marker})\n", encoding="utf-8")

    assert main([str(prompt)]) == 0
    capsys.readouterr()
    assert not marker.exists()
