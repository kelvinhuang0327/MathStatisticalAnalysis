# ruff: noqa: RUF001 -- Full-width punctuation and letters are intentional test inputs.

from __future__ import annotations

from pathlib import Path

import pytest
from tools.ci_acceptance_title import main


def _acceptance_title_workflow() -> str:
    repo_root = Path(__file__).resolve().parents[2]
    workflow_path = repo_root / ".github/workflows/acceptance-title.yml"
    return workflow_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("marker", ("[驗收未完成]", "［驗收未完成］"))
def test_title_with_incomplete_acceptance_marker_fails(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    marker: str,
) -> None:
    monkeypatch.setenv("PR_TITLE", f"Feature {marker}")

    assert main() == 1
    assert "驗收未完成" in capsys.readouterr().out


def test_title_without_incomplete_acceptance_marker_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PR_TITLE", "Feature is ready")
    monkeypatch.setenv("PR_DRAFT", "false")

    assert main() == 0


def test_title_with_incomplete_marker_passes_for_draft(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PR_TITLE", "Feature [驗收未完成]")
    monkeypatch.setenv("PR_DRAFT", "true")

    assert main() == 0
    assert "Draft PR" in capsys.readouterr().out


def test_nonpass_status_is_allowed_while_pr_is_draft(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PR_TITLE", "Feature in progress")
    monkeypatch.setenv("PR_DRAFT", "true")
    monkeypatch.setenv("PR_BODY", "驗收狀態：K1=NOT_RUN")

    assert main() == 0
    assert "Draft PR acceptance status is pending" in capsys.readouterr().out


def test_empty_title_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PR_TITLE", "")
    monkeypatch.setenv("PR_DRAFT", "false")

    assert main() == 0


def test_empty_body_only_prints_reminder(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PR_TITLE", "Complete change")
    monkeypatch.setenv("PR_DRAFT", "false")
    monkeypatch.setenv("PR_BODY", "")

    assert main() == 0
    assert "Reminder" in capsys.readouterr().out


def test_missing_status_line_only_prints_reminder(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PR_TITLE", "Complete change")
    monkeypatch.setenv("PR_DRAFT", "false")
    monkeypatch.setenv("PR_BODY", "未完成清單：舊 PR 不必補新格式。NOT RUN 不算 PASS。")

    assert main() == 0
    assert "Reminder" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("status_line", "expected_message"),
    (
        ("驗收狀態：K1=PASS K2=PASS K3=PASS", "Acceptance status line passes"),
        ("驗收狀態：K1=NOT_RUN K2=PASS", "K1"),
        ("驗收狀態：K1=FAIL K2=PASS", "K1"),
        ("驗收狀態：K1=UNKNOWN", "K1"),
        ("驗收狀態：K1=PARTIAL", "K1"),
        ("驗收狀態：K1=PENDING", "K1"),
    ),
)
def test_required_statuses_must_be_pass(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status_line: str,
    expected_message: str,
) -> None:
    monkeypatch.setenv("PR_TITLE", "Complete change")
    monkeypatch.setenv("PR_DRAFT", "false")
    monkeypatch.setenv("PR_BODY", f"Summary\n\n{status_line}\n")

    result = main()

    assert result == (0 if "line passes" in expected_message else 1)
    assert expected_message in capsys.readouterr().out


def test_optional_status_does_not_block(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PR_TITLE", "Complete change")
    monkeypatch.setenv("PR_DRAFT", "false")
    monkeypatch.setenv("PR_BODY", "驗收狀態：K1=PASS K2=NOT_RUN（非必過）")

    assert main() == 0
    assert "line passes" in capsys.readouterr().out


def test_status_line_reports_missing_item(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PR_TITLE", "Complete change")
    monkeypatch.setenv("PR_DRAFT", "false")
    monkeypatch.setenv("PR_BODY", "驗收狀態：K1=PASS K3=PASS")

    assert main() == 1
    output = capsys.readouterr().out
    assert "missing item(s): K2" in output


def test_status_line_rejects_duplicate_item(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PR_TITLE", "Complete change")
    monkeypatch.setenv("PR_DRAFT", "false")
    monkeypatch.setenv("PR_BODY", "驗收狀態：K1=PASS K1=FAIL K2=PASS")

    assert main() == 1
    assert "duplicate item(s): K1" in capsys.readouterr().out


@pytest.mark.parametrize(
    "status_line",
    (
        "驗收狀態: K1=PASS",
        "驗收狀態：Ｋ１＝ＰＡＳＳ",
    ),
)
def test_status_line_accepts_halfwidth_and_fullwidth_symbols(
    monkeypatch: pytest.MonkeyPatch,
    status_line: str,
) -> None:
    monkeypatch.setenv("PR_TITLE", "Complete change")
    monkeypatch.setenv("PR_DRAFT", "false")
    monkeypatch.setenv("PR_BODY", status_line)

    assert main() == 0


def test_status_line_is_found_in_a_long_description(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PR_TITLE", "Complete change")
    monkeypatch.setenv("PR_DRAFT", "false")
    monkeypatch.setenv(
        "PR_BODY",
        "背景說明\n" + ("這是一段很長的說明文字。" * 30_000) + "\n驗收狀態：K1=PASS K2=PASS",
    )

    assert main() == 0


def test_status_line_treats_quotes_and_command_characters_as_data(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    marker = tmp_path / "must-not-be-created"
    monkeypatch.setenv("PR_TITLE", "Complete change")
    monkeypatch.setenv("PR_DRAFT", "false")
    monkeypatch.setenv(
        "PR_BODY",
        f'驗收狀態：K1=PASS "quoted"; $(touch {marker})',
    )

    assert main() == 1
    assert "invalid token position" in capsys.readouterr().out
    assert not marker.exists()


def test_workflow_runs_for_both_draft_state_transitions() -> None:
    workflow = _acceptance_title_workflow()

    assert "      - ready_for_review\n" in workflow
    assert "      - converted_to_draft\n" in workflow


def test_workflow_runs_for_title_edits_and_synchronization() -> None:
    workflow = _acceptance_title_workflow()

    assert "      - edited\n" in workflow
    assert "      - synchronize\n" in workflow


def test_workflow_cancels_only_superseded_runs_for_the_same_pr() -> None:
    workflow = _acceptance_title_workflow()

    assert "  group: acceptance-title-gate-${{ github.event.pull_request.number }}\n" in workflow
    assert "  cancel-in-progress: true\n" in workflow


def test_workflow_uses_read_only_checkout_permission() -> None:
    workflow = _acceptance_title_workflow()

    assert "permissions:\n  contents: read\n" in workflow


def test_workflow_passes_pr_body_as_data_through_environment() -> None:
    workflow = _acceptance_title_workflow()

    assert "PR_BODY: ${{ github.event.pull_request.body }}" in workflow
    assert "run: python3 -B tools/ci_acceptance_title.py" in workflow
