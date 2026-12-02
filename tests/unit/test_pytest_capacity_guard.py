from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
_CONFTEST_PATH = _REPOSITORY_ROOT / "conftest.py"
_CONFTEST_SPEC = importlib.util.spec_from_file_location(
    "msa_pytest_capacity_conftest", _CONFTEST_PATH
)
assert _CONFTEST_SPEC is not None and _CONFTEST_SPEC.loader is not None
_CAPACITY_PLUGIN = importlib.util.module_from_spec(_CONFTEST_SPEC)
_CONFTEST_SPEC.loader.exec_module(_CAPACITY_PLUGIN)

_GIB = 1024**3


class _FakeItem:
    def __init__(
        self,
        path: Path,
        *,
        real_draw_authority: bool = False,
        synthetic: bool = False,
    ) -> None:
        self.path = path
        self._real_draw_authority = real_draw_authority
        self._synthetic = synthetic

    def get_closest_marker(self, name: str) -> object | None:
        if name == "real_draw_authority_db" and self._real_draw_authority:
            return object()
        if name == "synthetic" and self._synthetic:
            return object()
        return None


def _fake_config(root: Path, selected_path: str | None, *, markexpr: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        rootpath=root,
        option=SimpleNamespace(
            file_or_dir=[selected_path] if selected_path else [],
            basetemp=None,
            markexpr=markexpr,
        ),
        addinivalue_line=lambda _name, _line: None,
    )


def test_unit_pytest_runs_below_large_floor(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        _CAPACITY_PLUGIN.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=20 * _GIB),
    )
    config = _fake_config(tmp_path, "tests/unit/test_example.py")

    _CAPACITY_PLUGIN.pytest_configure(config)
    session = SimpleNamespace(
        config=config,
        items=[_FakeItem(tmp_path / "tests/unit/test_example.py")],
    )
    _CAPACITY_PLUGIN.pytest_collection_finish(session)


def test_synthetic_marker_run_passes_below_large_floor(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        _CAPACITY_PLUGIN.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=20 * _GIB),
    )
    config = _fake_config(tmp_path, None, markexpr="synthetic")
    _CAPACITY_PLUGIN.pytest_configure(config)
    session = SimpleNamespace(
        config=config,
        items=[
            _FakeItem(
                tmp_path / "tests/integration/test_synthetic.py",
                synthetic=True,
            )
        ],
    )

    _CAPACITY_PLUGIN.pytest_collection_finish(session)


def test_large_pytest_keeps_30_gib_floor_and_output_headroom(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        _CAPACITY_PLUGIN.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=32 * _GIB),
    )
    config = _fake_config(tmp_path, "tests/integration/test_example.py")

    with pytest.raises(pytest.UsageError, match="large/formal"):
        _CAPACITY_PLUGIN.pytest_configure(config)


def test_unit_collection_with_real_draw_authority_keeps_large_floor(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        _CAPACITY_PLUGIN.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=20 * _GIB),
    )
    config = _fake_config(tmp_path, "tests/unit/test_example.py")
    _CAPACITY_PLUGIN.pytest_configure(config)
    session = SimpleNamespace(
        config=config,
        items=[
            _FakeItem(
                tmp_path / "tests/unit/test_example.py",
                real_draw_authority=True,
            )
        ],
    )

    with pytest.raises(pytest.UsageError, match="large/formal"):
        _CAPACITY_PLUGIN.pytest_collection_finish(session)


def test_unit_pytest_retains_three_gib_output_budget(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        _CAPACITY_PLUGIN.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=2 * _GIB),
    )
    config = _fake_config(tmp_path, "tests/unit/test_example.py")

    with pytest.raises(pytest.UsageError, match="unit/synthetic"):
        _CAPACITY_PLUGIN.pytest_configure(config)


def test_production_runner_capacity_guard_remains_active(monkeypatch, tmp_path: Path) -> None:
    from lottolab.interfaces.cli import research_backtest_runner

    paths = SimpleNamespace(
        database=SimpleNamespace(stat=lambda: SimpleNamespace(st_size=1 * _GIB)),
        data_directory=tmp_path,
    )
    monkeypatch.setattr(
        research_backtest_runner.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=7 * _GIB),
    )

    with pytest.raises(research_backtest_runner.ResearchBacktestCliError) as error:
        research_backtest_runner._verify_production_disk_space(paths)
    assert error.value.reason_code == "INSUFFICIENT_PRODUCTION_DISK_SPACE"

    monkeypatch.setattr(
        research_backtest_runner.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=8 * _GIB),
    )
    research_backtest_runner._verify_production_disk_space(paths)
