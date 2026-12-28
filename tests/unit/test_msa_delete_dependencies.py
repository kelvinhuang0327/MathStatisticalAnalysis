"""The delete tool's dependency list must cover everything it really loads."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from tools import msa_main_freshness

ROOT = Path(__file__).resolve().parents[2]
_LOADED_MODULES = """
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
sys.path[:0] = [str(root), str(root / "src")]
__import__(sys.argv[2])
for module in list(sys.modules.values()):
    origin = getattr(module, "__file__", None)
    if origin:
        path = Path(origin).resolve()
        if path.is_relative_to(root / "tools") or path.is_relative_to(root / "src"):
            print(path.relative_to(root).as_posix())
"""


def _loaded(root: Path, tool_name: str) -> set[str]:
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", _LOADED_MODULES, str(root), f"tools.{tool_name}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return set(result.stdout.split())


def _closure(root: Path, tool_name: str) -> frozenset[str]:
    msa_main_freshness.tool_dependency_paths.cache_clear()
    paths = msa_main_freshness.tool_dependency_paths(str(root), tool_name)
    assert paths is not None
    return paths


def _copy_tools(tmp_path: Path) -> Path:
    root = tmp_path / "copy"
    shutil.copytree(ROOT / "tools", root / "tools", ignore=shutil.ignore_patterns("__pycache__"))
    return root


@pytest.mark.parametrize("tool_name", ["msa_delete", "msa_merge_marker_retire"])
def test_dependency_list_covers_every_loaded_module(tool_name: str) -> None:
    loaded = _loaded(ROOT, tool_name)

    assert f"tools/{tool_name}.py" in loaded
    assert loaded - _closure(ROOT, tool_name) == set()


def test_delete_dependency_list_includes_runtime_protection_file() -> None:
    assert "tools/protected_paths.txt" in _closure(ROOT, "msa_delete")


@pytest.mark.parametrize(
    "statement",
    ["from tools import msa_extra", "import msa_extra"],
)
def test_completeness_check_catches_a_newly_imported_module(
    tmp_path: Path, statement: str
) -> None:
    root = _copy_tools(tmp_path)
    previous = _closure(root, "msa_delete")
    (root / "tools/msa_extra.py").write_text("VALUE = 1\n", encoding="utf-8")
    delete_tool = root / "tools/msa_delete.py"
    source = delete_tool.read_text(encoding="utf-8")
    marker = "CANONICAL_REPO = Path("
    injected = f"sys.path.insert(0, str(Path(__file__).parent))\n{statement}\n{marker}"
    delete_tool.write_text(source.replace(marker, injected, 1), encoding="utf-8")

    # The list made before the import fails the completeness check.
    assert "tools/msa_extra.py" in _loaded(root, "msa_delete") - previous
    # The derived list picks the new module up.
    assert "tools/msa_extra.py" in _closure(root, "msa_delete")


@pytest.mark.parametrize(
    "statement",
    ["import importlib", "from importlib import import_module", "__import__('os')"],
)
def test_dynamic_import_makes_the_delete_dependencies_undecidable(
    tmp_path: Path, statement: str
) -> None:
    root = _copy_tools(tmp_path)
    with (root / "tools/msa_delete.py").open("a", encoding="utf-8") as handle:
        handle.write(f"\n{statement}\n")
    msa_main_freshness.tool_dependency_paths.cache_clear()

    assert msa_main_freshness.tool_dependency_paths(str(root), "msa_delete") is None


def test_marker_retire_is_judged_by_its_own_dependency_list() -> None:
    marker = _closure(ROOT, "msa_merge_marker_retire")

    assert "tools/msa_merge_marker_retire.py" in marker
    assert "tools/msa_delete.py" not in marker
    assert "tools/protected_paths.txt" not in marker
