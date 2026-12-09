"""Keep lightweight unit pytest independent of the large-run disk floor."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest

_GIB = 1024**3
_UNIT_TEST_MINIMUM_FREE_BYTES = 3 * _GIB
_LARGE_TEST_MINIMUM_FREE_BYTES = 30 * _GIB
_PYTEST_OUTPUT_HEADROOM_BYTES = 3 * _GIB
_REAL_DRAW_AUTHORITY_MARKER = "real_draw_authority_db"
_READONLY_DRAW_AUTHORITY_MARKER = "readonly_draw_authority_db"
_SYNTHETIC_MARKER = "synthetic"
_LIGHTWEIGHT_RUN_ATTRIBUTE = "_msa_lightweight_pytest"


def _resolved_test_paths(config: pytest.Config) -> list[Path]:
    root = Path(config.rootpath).resolve(strict=True)
    configured = getattr(config.option, "file_or_dir", ())
    paths: list[Path] = []
    for value in configured:
        path_text = str(value).split("::", 1)[0]
        if not path_text:
            continue
        path = Path(path_text).expanduser()
        if not path.is_absolute():
            path = root / path
        paths.append(path.resolve(strict=False))
    return paths


def _selects_only_unit_tests(config: pytest.Config) -> bool:
    root = Path(config.rootpath).resolve(strict=True)
    lightweight_roots = tuple(
        (root / "tests" / name).resolve(strict=False) for name in ("unit", "architecture")
    )
    paths = _resolved_test_paths(config)
    return bool(paths) and all(
        any(path == base or path.is_relative_to(base) for base in lightweight_roots)
        for path in paths
    )


def _selects_synthetic_tests(config: pytest.Config) -> bool:
    return getattr(config.option, "markexpr", "").strip() == _SYNTHETIC_MARKER


def _is_lightweight_unit_collection(session: pytest.Session) -> bool:
    root = Path(session.config.rootpath).resolve(strict=True)
    unit_root = (root / "tests" / "unit").resolve(strict=False)
    architecture_root = (root / "tests" / "architecture").resolve(strict=False)
    items = getattr(session, "items", ())
    if not items:
        return True
    has_authority_item = False
    for item in items:
        item_path = Path(item.path).resolve(strict=False)
        is_unit_test = item_path == unit_root or item_path.is_relative_to(unit_root)
        is_architecture_test = item_path.is_relative_to(architecture_root)
        is_synthetic_test = item.get_closest_marker(_SYNTHETIC_MARKER) is not None
        if not (is_unit_test or is_architecture_test or is_synthetic_test):
            return False
        has_authority_marker = item.get_closest_marker(_REAL_DRAW_AUTHORITY_MARKER) is not None
        has_readonly_marker = item.get_closest_marker(_READONLY_DRAW_AUTHORITY_MARKER) is not None
        if has_authority_marker:
            has_authority_item = True
            if not is_unit_test or not has_readonly_marker:
                return False
    if has_authority_item:
        return all(
            (item_path := Path(item.path).resolve(strict=False)).is_relative_to(unit_root)
            and item.get_closest_marker(_REAL_DRAW_AUTHORITY_MARKER) is not None
            and item.get_closest_marker(_READONLY_DRAW_AUTHORITY_MARKER) is not None
            for item in items
        )
    return True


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


def _check_pytest_capacity(config: pytest.Config, *, lightweight: bool) -> None:
    minimum = (
        _UNIT_TEST_MINIMUM_FREE_BYTES
        if lightweight
        else _LARGE_TEST_MINIMUM_FREE_BYTES + _PYTEST_OUTPUT_HEADROOM_BYTES
    )
    for destination in _pytest_destinations(config):
        available = shutil.disk_usage(destination).free
        if available < minimum:
            mode = "unit/synthetic" if lightweight else "large/formal"
            raise pytest.UsageError(
                f"pytest {mode} disk budget refused: {available} bytes available, "
                f"{minimum} bytes required at {destination}"
            )


def pytest_configure(config: pytest.Config) -> None:
    """Check disk before collection, with a smaller floor for lightweight runs."""
    config.addinivalue_line(
        "markers", "synthetic: synthetic tests that do not access production data"
    )
    config.addinivalue_line(
        "markers",
        "readonly_draw_authority_db: explicitly read-only tests using "
        "the real draw authority database",
    )
    lightweight = _selects_only_unit_tests(config) or _selects_synthetic_tests(config)
    setattr(config, _LIGHTWEIGHT_RUN_ATTRIBUTE, lightweight)
    _check_pytest_capacity(config, lightweight=lightweight)


def pytest_collection_finish(session: pytest.Session) -> None:
    """Keep real-draw or mixed collections behind the large-run floor."""
    config = session.config
    if not getattr(config, _LIGHTWEIGHT_RUN_ATTRIBUTE, False):
        return
    if _is_lightweight_unit_collection(session):
        return
    _check_pytest_capacity(config, lightweight=False)
