from __future__ import annotations

from collections.abc import Iterator

import pytest


@pytest.fixture(scope="session", autouse=True)
def avoid_live_official_tool_version_checks() -> Iterator[None]:
    """Unit tests use their temporary repositories, never the developer checkout."""
    from tools import msa_backup_retention, msa_delete, msa_merge, msa_promote

    patcher = pytest.MonkeyPatch()

    def allow_test_call(*_args: object, **_kwargs: object) -> int:
        return 0

    for module in (msa_backup_retention, msa_delete, msa_merge, msa_promote):
        patcher.setattr(module, "check_official_tool_version", allow_test_call)
    yield None
    patcher.undo()
