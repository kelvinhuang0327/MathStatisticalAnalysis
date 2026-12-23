from __future__ import annotations

from pathlib import Path

import pytest
from tools.msa_import_dependents import ImportGraphError, affected_files


def _write(root: Path, relative: str, source: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def test_tracks_transitive_relative_imports_package_exports_and_try_paths(tmp_path: Path) -> None:
    _write(tmp_path, "src/pkg/__init__.py", "from .engine import calculate\n")
    _write(tmp_path, "src/pkg/engine.py", "def calculate() -> int: return 1\n")
    _write(tmp_path, "src/pkg/bridge.py", "from . import engine\n")
    _write(
        tmp_path,
        "src/client.py",
        "from pkg import calculate\n"
        "try:\n from pkg import bridge\n"
        "except ImportError:\n from pkg import engine\n",
    )

    assert affected_files(tmp_path, ["src/pkg/engine.py"]) == {
        "src/pkg/engine.py",
        "src/pkg/__init__.py",
        "src/pkg/bridge.py",
        "src/client.py",
    }
    assert affected_files(tmp_path, ["src/pkg/engine.py"], transitive=False) == {
        "src/pkg/engine.py",
        "src/pkg/__init__.py",
        "src/pkg/bridge.py",
        "src/client.py",
    }


def test_from_package_import_module_resolves_child_module(tmp_path: Path) -> None:
    _write(tmp_path, "src/pkg/__init__.py", "")
    _write(tmp_path, "src/pkg/child.py", "VALUE = 1\n")
    _write(tmp_path, "src/consumer.py", "from pkg import child\n")

    assert affected_files(tmp_path, ["src/pkg/child.py"]) == {
        "src/pkg/child.py",
        "src/consumer.py",
    }


def test_conftest_affects_tests_in_its_directory_tree_only(tmp_path: Path) -> None:
    _write(tmp_path, "tests/conftest.py", "VALUE = 1\n")
    _write(tmp_path, "tests/unit/conftest.py", "VALUE = 2\n")
    _write(tmp_path, "tests/unit/test_one.py", "def test_one(): pass\n")
    _write(tmp_path, "tests/integration/test_two.py", "def test_two(): pass\n")
    _write(tmp_path, "tools/test_script.py", "VALUE = 3\n")

    assert affected_files(tmp_path, ["tests/unit/conftest.py"]) == {
        "tests/unit/conftest.py",
        "tests/unit/test_one.py",
    }
    assert affected_files(tmp_path, ["tests/conftest.py"]) == {
        "tests/conftest.py",
        "tests/unit/conftest.py",
        "tests/unit/test_one.py",
        "tests/integration/test_two.py",
    }


def test_unparseable_python_fails_closed(tmp_path: Path) -> None:
    _write(tmp_path, "src/broken.py", "def broken(:\n")

    with pytest.raises(ImportGraphError, match=r"cannot parse src/broken.py"):
        affected_files(tmp_path, ["src/broken.py"])


def test_missing_changed_file_fails_closed(tmp_path: Path) -> None:
    _write(tmp_path, "src/good.py", "VALUE = 1\n")

    with pytest.raises(ImportGraphError, match="missing from checkout"):
        affected_files(tmp_path, ["src/missing.py"])
