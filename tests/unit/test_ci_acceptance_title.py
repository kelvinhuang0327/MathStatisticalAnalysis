from __future__ import annotations

import pytest
from tools.ci_acceptance_title import main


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
