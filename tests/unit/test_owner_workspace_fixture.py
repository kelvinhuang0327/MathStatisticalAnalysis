"""The owner-workspace helper finds evidence roots without a laptop path."""

from __future__ import annotations

from pathlib import Path

import pytest
from tests.fixtures.owner_workspace import OWNER_WORKSPACE_ENV, owner_workspace


def test_finds_the_nearest_parent_with_task_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(OWNER_WORKSPACE_ENV, raising=False)
    workspace = tmp_path / "workspace"
    (workspace / ".task-data").mkdir(parents=True)
    checkout = workspace / ".worktrees" / "repo" / "branch"
    checkout.mkdir(parents=True)
    (checkout / ".task-data").mkdir()  # the checkout's own folder is never the workspace
    assert owner_workspace(checkout) == workspace


def test_environment_overrides_and_missing_workspace_does_not_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = tmp_path / "repo"
    checkout.mkdir()
    monkeypatch.delenv(OWNER_WORKSPACE_ENV, raising=False)
    assert not owner_workspace(checkout).exists()
    monkeypatch.setenv(OWNER_WORKSPACE_ENV, str(tmp_path / "elsewhere"))
    assert owner_workspace(checkout) == tmp_path / "elsewhere"
