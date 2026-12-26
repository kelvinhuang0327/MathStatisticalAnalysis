from __future__ import annotations

from types import ModuleType

import pytest


def _allow_synthetic_cli_call(*_args: object, **_kwargs: object) -> int:
    return 0


def stub_official_tool_version(
    monkeypatch: pytest.MonkeyPatch, module: ModuleType
) -> None:
    """Keep synthetic CLI tests independent of the developer checkout's Git refs."""
    monkeypatch.setattr(module, "check_official_tool_version", _allow_synthetic_cli_call)
