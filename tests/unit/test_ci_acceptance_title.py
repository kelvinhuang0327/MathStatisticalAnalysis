from __future__ import annotations

from pathlib import Path

import pytest
from tools.ci_acceptance_title import main


def _acceptance_title_workflow() -> str:
    repo_root = Path(__file__).resolve().parents[2]
    workflow_path = repo_root / ".github/workflows/acceptance-title.yml"
    return workflow_path.read_text(encoding="utf-8")


@pytest.mark.parametrize("marker", ("[驗收未完成]", "［驗收未完成］"))  # noqa: RUF001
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


def test_empty_title_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PR_TITLE", "")
    monkeypatch.setenv("PR_DRAFT", "false")

    assert main() == 0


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
