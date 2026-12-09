from __future__ import annotations

import importlib.util
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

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
_REAL_DRAW_AUTHORITY_MARKER = "real_draw_authority_db"
_READONLY_DRAW_AUTHORITY_MARKER = "readonly_draw_authority_db"
_SYNTHETIC_MARKER = "synthetic"


@dataclass(frozen=True)
class _FakeDiskUsage:
    total: int
    used: int
    free: int


class _FakeItem:
    def __init__(self, path: Path, *, marker_names: set[str] | None = None) -> None:
        self.path = path
        self._marker_names = marker_names or set()

    def get_closest_marker(self, name: str) -> object | None:
        return name if name in self._marker_names else None


@dataclass(frozen=True)
class _FakeOption:
    file_or_dir: list[str]
    basetemp: Path | None
    markexpr: str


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


def _fake_config(
    root: Path,
    selected_paths: Sequence[str] = (),
    *,
    markexpr: str = "",
) -> _FakeConfig:
    return _FakeConfig(
        rootpath=root,
        option=_FakeOption(
            file_or_dir=list(selected_paths),
            basetemp=None,
            markexpr=markexpr,
        ),
    )


def _apply_collection(config: _FakeConfig, items: list[_FakeItem]) -> None:
    _CAPACITY_PLUGIN.pytest_configure(cast(pytest.Config, config))
    session = _FakeSession(config=config, items=items)
    _CAPACITY_PLUGIN.pytest_collection_finish(cast(pytest.Session, session))


def _authority_item(path: Path, *, readonly: bool) -> _FakeItem:
    markers = {_REAL_DRAW_AUTHORITY_MARKER}
    if readonly:
        markers.add(_READONLY_DRAW_AUTHORITY_MARKER)
    return _FakeItem(path, marker_names=markers)


@pytest.mark.parametrize(("free_gib", "refused"), [(2, True), (3, False), (20, False)])
def test_unit_pytest_uses_three_gib_minimum(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    free_gib: int,
    refused: bool,
) -> None:
    _set_free_space(monkeypatch, free_gib * _GIB)
    config = _fake_config(tmp_path, ["tests/unit/test_example.py"])
    item = _FakeItem(tmp_path / "tests/unit/test_example.py")

    if refused:
        with pytest.raises(pytest.UsageError, match="unit/synthetic"):
            _apply_collection(config, [item])
    else:
        _apply_collection(config, [item])


@pytest.mark.parametrize(("free_gib", "refused"), [(2, True), (3, False), (20, False)])
def test_architecture_collection_uses_lightweight_floor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, free_gib: int, refused: bool
) -> None:
    _set_free_space(monkeypatch, free_gib * _GIB)
    selected = "tests/architecture/test_example.py"
    config = _fake_config(tmp_path, [selected])
    if refused:
        with pytest.raises(pytest.UsageError, match="unit/synthetic"):
            _apply_collection(config, [_FakeItem(tmp_path / selected)])
    else:
        _apply_collection(config, [_FakeItem(tmp_path / selected)])


def test_architecture_authority_marker_keeps_large_floor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _set_free_space(monkeypatch, 20 * _GIB)
    selected = "tests/architecture/test_authority.py"
    config = _fake_config(tmp_path, [selected])
    with pytest.raises(pytest.UsageError, match="large/formal"):
        _apply_collection(config, [_authority_item(tmp_path / selected, readonly=True)])


@pytest.mark.parametrize(("free_gib", "refused"), [(2, True), (3, False), (20, False)])
def test_synthetic_collection_uses_three_gib_minimum(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    free_gib: int,
    refused: bool,
) -> None:
    _set_free_space(monkeypatch, free_gib * _GIB)
    config = _fake_config(tmp_path, markexpr=_SYNTHETIC_MARKER)
    item = _FakeItem(
        tmp_path / "tests/integration/test_synthetic.py",
        marker_names={_SYNTHETIC_MARKER},
    )

    if refused:
        with pytest.raises(pytest.UsageError, match="unit/synthetic"):
            _apply_collection(config, [item])
    else:
        _apply_collection(config, [item])


@pytest.mark.parametrize(("free_gib", "refused"), [(2, True), (3, False), (20, False)])
def test_readonly_authority_unit_collection_uses_three_gib_minimum(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    free_gib: int,
    refused: bool,
) -> None:
    _set_free_space(monkeypatch, free_gib * _GIB)
    first_path = tmp_path / "tests/unit/test_exact_native_replay.py"
    config = _fake_config(
        tmp_path,
        [
            "tests/unit/test_exact_native_replay.py::test_replay_cell_is_deterministic_across_repeated_calls",
            "tests/unit/test_exact_native_replay.py::test_evolution_engine_monkeypatch_targets_unreachable_over_fixture",
        ],
    )
    items = [
        _authority_item(first_path, readonly=True),
        _authority_item(first_path, readonly=True),
    ]

    if refused:
        with pytest.raises(pytest.UsageError, match="unit/synthetic"):
            _apply_collection(config, items)
    else:
        _apply_collection(config, items)


@pytest.mark.parametrize(("free_gib", "refused"), [(32, True), (33, False)])
def test_unannotated_authority_unit_collection_keeps_large_floor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    free_gib: int,
    refused: bool,
) -> None:
    _set_free_space(monkeypatch, free_gib * _GIB)
    config = _fake_config(tmp_path, ["tests/unit/test_authority.py"])
    item = _authority_item(tmp_path / "tests/unit/test_authority.py", readonly=False)

    if refused:
        with pytest.raises(pytest.UsageError, match="large/formal"):
            _apply_collection(config, [item])
    else:
        _apply_collection(config, [item])


@pytest.mark.parametrize(("free_gib", "refused"), [(32, True), (33, False)])
def test_readonly_authority_mixed_with_unmarked_unit_keeps_large_floor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    free_gib: int,
    refused: bool,
) -> None:
    _set_free_space(monkeypatch, free_gib * _GIB)
    selected = "tests/unit/test_exact_native_replay.py"
    config = _fake_config(tmp_path, [selected])
    items = [
        _authority_item(tmp_path / selected, readonly=True),
        _FakeItem(tmp_path / "tests/unit/test_other.py"),
    ]

    if refused:
        with pytest.raises(pytest.UsageError, match="large/formal"):
            _apply_collection(config, items)
    else:
        _apply_collection(config, items)


@pytest.mark.parametrize(
    "selected_paths",
    [[], ["tests/integration/test_example.py"], ["tests/large/test_example.py"]],
)
@pytest.mark.parametrize(("free_gib", "refused"), [(32, True), (33, False)])
def test_default_integration_and_large_collections_keep_33_gib_floor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    selected_paths: list[str],
    free_gib: int,
    refused: bool,
) -> None:
    _set_free_space(monkeypatch, free_gib * _GIB)
    config = _fake_config(tmp_path, selected_paths)

    if refused:
        with pytest.raises(pytest.UsageError, match="large/formal"):
            _apply_collection(config, [])
    else:
        _apply_collection(config, [])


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
