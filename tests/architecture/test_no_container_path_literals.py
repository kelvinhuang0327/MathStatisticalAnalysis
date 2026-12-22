"""Product code must not spell out a folder that holds everyone's work.

``msa_delete`` protects every absolute path written in ``src/lottolab`` or
``tools``. A literal for a whole container folder therefore protects every
worktree or task folder inside it, and none of them can be deleted. This
happened on 2026-12-12 (14.63 GiB stuck) and again on 2026-12-22 (#968).

The check reuses the extraction and overlap rules of ``msa_delete`` itself, so
the two cannot drift apart. Derive such a folder from the main checkout instead,
for example ``main_checkout.parent / ".task-worktrees"``.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from tools import msa_delete

_ROOT = Path(__file__).resolve().parents[2]
_MAIN = msa_delete.CANONICAL_REPO
_CONTAINERS = (
    _MAIN.parent / ".task-worktrees",
    _MAIN.parent / ".worktrees",
    _MAIN / ".task-data",
    _MAIN / ".task-data" / "_scratch",
    _MAIN / ".task-worktrees",
    _MAIN / ".worktrees",
)
_PROBE = "container-literal-probe"


def _product_references(repo: Path) -> list[msa_delete.ProtectedPath]:
    manager = msa_delete.DeleteManager(
        msa_delete.Runtime(
            repo=repo,
            protected_file=repo / "tools/protected_paths.txt",
            home=repo / "no-home",
            trash=repo / "no-trash",
            log_root=repo / "no-log",
            main_checkout=_MAIN,
        )
    )
    return manager._product_references(None)  # pyright: ignore[reportPrivateUsage]


def _locations(repo: Path, literal: Path) -> list[str]:
    result = subprocess.run(
        [
            *("git", "grep", "--no-index", "-I", "-n", "-F", "-e", str(literal)),
            *("--", "src/lottolab", "tools"),
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
    )
    return [":".join(line.split(":", 2)[:2]) for line in result.stdout.splitlines()]


def _offenders(repo: Path) -> list[str]:
    references = _product_references(repo)
    snapshot = msa_delete.ProtectionSnapshot(paths=references)
    found: list[str] = []
    for container in _CONTAINERS:
        blocking = msa_delete.protected_overlap(container / _PROBE, snapshot)
        if blocking is not None:
            where = ", ".join(_locations(repo, blocking.path)) or "unknown location"
            found.append(f"{container} is blocked by the literal {blocking.path} in {where}")
    return found


def test_no_product_literal_blocks_a_whole_container() -> None:
    assert _product_references(_ROOT), "the scan found no path at all; it is not scanning"
    assert _offenders(_ROOT) == []


@pytest.mark.parametrize(
    "container", [path for path in _CONTAINERS if path.name == ".task-worktrees"], ids=str
)
def test_scan_reports_the_file_that_blocks_a_container(tmp_path: Path, container: Path) -> None:
    (tmp_path / "src/lottolab").mkdir(parents=True)
    tool = tmp_path / "tools/new_tool.py"
    tool.parent.mkdir()
    tool.write_text(f'ROOT = Path("{container}")\n', encoding="utf-8")

    offenders = _offenders(tmp_path)

    assert len(offenders) == 1
    assert str(container) in offenders[0]
    assert "tools/new_tool.py:1" in offenders[0]


def test_scan_allows_one_named_folder_inside_a_container(tmp_path: Path) -> None:
    (tmp_path / "src/lottolab").mkdir(parents=True)
    tool = tmp_path / "tools/new_tool.py"
    tool.parent.mkdir()
    tool.write_text(f'ONE = Path("{_CONTAINERS[0] / "one-task"}")\n', encoding="utf-8")

    assert _offenders(tmp_path) == []
