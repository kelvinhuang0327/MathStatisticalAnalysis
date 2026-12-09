"""Check disk capacity for pytest output and explicitly large tests."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest

_GIB = 1024**3
_MINIMUM_FREE_BYTES = 3 * _GIB
_LARGE_TEST_MINIMUM_FREE_BYTES = 30 * _GIB


def _existing_directory(path: Path) -> Path:
    candidate = path.expanduser()
    while not candidate.exists():
        candidate = candidate.parent
    if not candidate.is_dir():
        raise pytest.UsageError(f"pytest output path is not a directory: {path}")
    return candidate.resolve(strict=True)


def _pytest_destinations(config: pytest.Config) -> list[Path]:
    root = Path(config.rootpath).resolve(strict=True)
    configured_basetemp = getattr(config.option, "basetemp", None)
    temp_path = Path(configured_basetemp) if configured_basetemp else Path(tempfile.gettempdir())
    destinations: dict[int, Path] = {}
    for destination in (root, _existing_directory(temp_path)):
        destinations.setdefault(destination.stat().st_dev, destination)
    return list(destinations.values())


def _check_pytest_capacity(config: pytest.Config, *, minimum: int, reason: str) -> None:
    for destination in _pytest_destinations(config):
        available = shutil.disk_usage(destination).free
        if available < minimum:
            raise pytest.UsageError(
                f"pytest disk budget refused ({reason}): {available} bytes available, "
                f"{minimum} bytes required at {destination}"
            )


def pytest_configure(config: pytest.Config) -> None:
    """Require a minimum for every run before collection starts."""
    config.addinivalue_line(
        "markers", "synthetic: synthetic tests that do not access production data"
    )
    config.addinivalue_line(
        "markers",
        "readonly_draw_authority_db: explicitly read-only tests using "
        "the real draw authority database",
    )
    _check_pytest_capacity(config, minimum=_MINIMUM_FREE_BYTES, reason="all tests need 3 GiB")


def pytest_collection_finish(session: pytest.Session) -> None:
    """Require more space only if a selected test carries the large_disk marker."""
    if any(item.get_closest_marker("large_disk") is not None for item in session.items):
        _check_pytest_capacity(
            session.config,
            minimum=_LARGE_TEST_MINIMUM_FREE_BYTES,
            reason="selected large_disk test needs 30 GiB",
        )
