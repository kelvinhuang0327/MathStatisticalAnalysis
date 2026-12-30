from __future__ import annotations

import sys
from collections.abc import Generator
from pathlib import Path
from typing import TextIO

import pytest
from pluggy import Result

_STDIN_BEFORE_TEST: dict[str, TextIO] = {}


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> Generator[None, Result[object]]:
    yield
    _STDIN_BEFORE_TEST[item.nodeid] = sys.stdin


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_teardown(
    item: pytest.Item, nextitem: pytest.Item | None
) -> Generator[None, Result[object]]:
    outcome = yield
    original = _STDIN_BEFORE_TEST.pop(item.nodeid, None)
    if original is not None and sys.stdin is not original:
        sys.stdin = original
        outcome.force_exception(
            AssertionError(f"{item.nodeid} changed sys.stdin and did not restore it")
        )


@pytest.fixture(autouse=True)
def isolate_lottolab_database_environment(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    if request.node.get_closest_marker("real_draw_authority_db") is not None:  # pyright: ignore[reportUnknownMemberType]
        monkeypatch.delenv("LOTTOLAB_DATA_DIR", raising=False)
    else:
        monkeypatch.setenv("LOTTOLAB_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LOTTOLAB_DATABASE_CONFIG", "")
    monkeypatch.setenv("LOTTOLAB_OFFICIAL_RANKING_SUMMARY_DISABLE", "1")


@pytest.fixture(autouse=True)
def isolate_msa_merge_space_lease(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    """Keep msa_merge tests off this machine's disk figures and run-guard records.

    Only patches a module the test already imported: importing the official tools
    here would pollute the certificate source-closure checks.
    """
    lease = sys.modules.get("tools.msa_space_lease")
    name = request.path.name
    if lease is None or not name.startswith(("test_msa_merge", "test_msa_clone_merge")):
        return
    monkeypatch.setattr(lease, "_read_available_bytes", lambda: 1 << 50)
    # msa_space_lease refuses writes from a checkout that differs from origin/main.

    def allow(*_args: object, **_kwargs: object) -> int:
        return 0

    monkeypatch.setattr(lease, "check_official_tool_version", allow)
    monkeypatch.setattr(lease, "DEFAULT_ROOT", tmp_path / "scratch" / "space-leases")
    monkeypatch.setattr(lease, "_ALLOWED_PATH_ROOTS", (*lease._ALLOWED_PATH_ROOTS, tmp_path))
