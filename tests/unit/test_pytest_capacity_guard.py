from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest

_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
_CONFTEST_SPEC = importlib.util.spec_from_file_location(
    "msa_pytest_capacity_conftest", _REPOSITORY_ROOT / "conftest.py"
)
assert _CONFTEST_SPEC is not None and _CONFTEST_SPEC.loader is not None
_CAPACITY_PLUGIN = importlib.util.module_from_spec(_CONFTEST_SPEC)
_CONFTEST_SPEC.loader.exec_module(_CAPACITY_PLUGIN)
_GIB = 1024**3


@dataclass(frozen=True)
class _FakeDiskUsage:
    total: int
    used: int
    free: int


class _FakeItem:
    def __init__(self, *markers: str) -> None:
        self.markers = set(markers)

    def get_closest_marker(self, name: str) -> object | None:
        return name if name in self.markers else None


@dataclass(frozen=True)
class _FakeOption:
    basetemp: Path | None = None


@dataclass
class _FakeConfig:
    rootpath: Path
    option: _FakeOption

    def addinivalue_line(self, _name: str, _line: str) -> None:
        return None


@dataclass(frozen=True)
class _FakeSession:
    config: _FakeConfig
    items: list[_FakeItem]


def _set_free_space(monkeypatch: pytest.MonkeyPatch, free_bytes: int) -> None:
    def fake_disk_usage(_path: Path) -> _FakeDiskUsage:
        total = 64 * _GIB
        return _FakeDiskUsage(total=total, used=total - free_bytes, free=free_bytes)

    monkeypatch.setattr(_CAPACITY_PLUGIN.shutil, "disk_usage", fake_disk_usage)


def _configure(root: Path) -> _FakeConfig:
    config = _FakeConfig(rootpath=root, option=_FakeOption())
    _CAPACITY_PLUGIN.pytest_configure(cast(pytest.Config, config))
    return config


def _collect(config: _FakeConfig, items: list[_FakeItem]) -> None:
    session = _FakeSession(config=config, items=items)
    _CAPACITY_PLUGIN.pytest_collection_finish(cast(pytest.Session, session))


@pytest.mark.parametrize(
    "items",
    [
        [],
        [_FakeItem()],
        [_FakeItem("synthetic")],
        [_FakeItem(), _FakeItem("real_draw_authority_db")],
        [_FakeItem("large_disk")],
    ],
)
def test_all_runs_refused_before_collection_below_three_gib(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, items: list[_FakeItem]
) -> None:
    _set_free_space(monkeypatch, 3 * _GIB - 1)
    with pytest.raises(pytest.UsageError, match="all tests need 3 GiB"):
        config = _configure(tmp_path)
        _collect(config, items)


@pytest.mark.parametrize("free_bytes", [3 * _GIB, 20 * _GIB, 30 * _GIB - 1])
@pytest.mark.parametrize(
    "items",
    [
        [],
        [_FakeItem()],
        [_FakeItem("synthetic")],
        [_FakeItem(), _FakeItem("real_draw_authority_db")],
    ],
)
def test_unmarked_collections_use_three_gib_floor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, free_bytes: int, items: list[_FakeItem]
) -> None:
    _set_free_space(monkeypatch, free_bytes)
    _collect(_configure(tmp_path), items)


@pytest.mark.parametrize("free_bytes", [3 * _GIB, 20 * _GIB, 30 * _GIB - 1])
def test_selected_large_disk_test_is_refused_below_thirty_gib(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, free_bytes: int
) -> None:
    _set_free_space(monkeypatch, free_bytes)
    config = _configure(tmp_path)
    with pytest.raises(pytest.UsageError, match="selected large_disk test needs 30 GiB"):
        _collect(config, [_FakeItem(), _FakeItem("large_disk")])


def test_selected_large_disk_test_accepts_exactly_thirty_gib(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_free_space(monkeypatch, 30 * _GIB)
    _collect(_configure(tmp_path), [_FakeItem("large_disk")])


def test_capacity_checks_every_output_destination(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first, second = tmp_path / "first", tmp_path / "second"

    def destinations(_config: pytest.Config) -> list[Path]:
        return [first, second]

    def disk_usage(path: Path) -> _FakeDiskUsage:
        return _FakeDiskUsage(64 * _GIB, 0, (2 if path == second else 40) * _GIB)

    monkeypatch.setattr(_CAPACITY_PLUGIN, "_pytest_destinations", destinations)
    monkeypatch.setattr(_CAPACITY_PLUGIN.shutil, "disk_usage", disk_usage)
    with pytest.raises(pytest.UsageError, match="all tests need 3 GiB"):
        _configure(tmp_path)


def test_production_runner_capacity_guard_remains_active(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from lottolab.infrastructure.persistence.research_schema import ResearchDataPaths
    from lottolab.interfaces.cli import research_backtest_runner

    # Keep direct coverage of the capacity guard without invoking the DB entrypoint.
    runner = research_backtest_runner
    verify_production_disk_space = (
        runner._verify_production_disk_space  # pyright: ignore[reportPrivateUsage]
    )
    database = tmp_path / "research.sqlite3"
    database.touch()
    with database.open("r+b") as database_file:
        database_file.truncate(1 * _GIB)
    paths = ResearchDataPaths(data_directory=tmp_path, database=database)

    _set_free_space(monkeypatch, 7 * _GIB)
    with pytest.raises(research_backtest_runner.ResearchBacktestCliError) as error:
        verify_production_disk_space(paths)
    assert error.value.reason_code == "INSUFFICIENT_PRODUCTION_DISK_SPACE"

    _set_free_space(monkeypatch, 8 * _GIB)
    verify_production_disk_space(paths)
