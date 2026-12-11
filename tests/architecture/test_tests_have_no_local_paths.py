"""Tests must not depend on the Owner's laptop paths or home directory.

AGENTS.md forbids unit tests from reading the real laptop home or
the home directory API. CI runs on Linux runners where those paths do not exist, so a
new reference turns into a CI-only failure (the g2-protect-fix runs on
Dec 10-11 2026 are one example).

Files that already mention such a path are frozen below. Some of them only use
the path as a string under test (guard hooks, protected path lists), so they are
not all bugs; the list may shrink but must not grow. A new test that needs a
local path should build it under ``tmp_path`` or skip when it is absent.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
TESTS_ROOT = REPO_ROOT / "tests"

# Split so this file does not match its own scan.
LOCAL_PATH_MARKERS = ("/Users/" + "kelvin", "Path." + "home(")

FROZEN_LOCAL_PATH_FILES = frozenset(
    {
        "tests/contract/test_b649_research_board_v2_api.py",
        "tests/contract/test_b649_research_record_archive_api.py",
        "tests/integration/test_replay_backfill.py",
        "tests/test_b649_sealed084_replays_api.py",
        "tests/unit/test_b649_consensus_promotion.py",
        "tests/unit/test_b649_cutover_checkpoint.py",
        "tests/unit/test_b649_goalc_local_scheduler.py",
        "tests/unit/test_b649_production_cutover.py",
        "tests/unit/test_b649_research_board_v2_reader.py",
        "tests/unit/test_b649_research_record_archive_reader.py",
        "tests/unit/test_change_aware_verification.py",
        "tests/unit/test_msa_delete.py",
        "tests/unit/test_msa_guard_hook.py",
        "tests/unit/test_protected_paths_coverage.py",
        "tests/unit/test_retrospective_decision_gate.py",
        "tests/unit/test_run_focused_pytest.py",
    }
)


def files_with_local_paths(root: Path, files: Iterable[Path]) -> set[str]:
    """Return repo-relative POSIX paths of files that mention a local path marker."""
    found: set[str] = set()
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        if any(marker in text for marker in LOCAL_PATH_MARKERS):
            found.add(path.relative_to(root).as_posix())
    return found


def _test_python_files() -> list[Path]:
    return sorted(TESTS_ROOT.rglob("*.py"))


def test_no_new_test_file_references_local_paths() -> None:
    found = files_with_local_paths(REPO_ROOT, _test_python_files())
    new = sorted(found - FROZEN_LOCAL_PATH_FILES)
    assert not new, (
        "These test files reference the laptop home directory; build paths "
        f"under tmp_path or pytest.skip when the path is absent: {new}"
    )


def test_frozen_list_has_no_stale_entries() -> None:
    found = files_with_local_paths(REPO_ROOT, _test_python_files())
    stale = sorted(FROZEN_LOCAL_PATH_FILES - found)
    assert not stale, f"Remove these files from FROZEN_LOCAL_PATH_FILES: {stale}"


def test_scanner_flags_each_marker(tmp_path: Path) -> None:
    clean = tmp_path / "tests" / "test_clean.py"
    laptop = tmp_path / "tests" / "test_laptop.py"
    home = tmp_path / "tests" / "unit" / "test_home.py"
    home.parent.mkdir(parents=True)
    clean.write_text("ROOT = tmp_path\n", encoding="utf-8")
    laptop.write_text(f"ROOT = '{LOCAL_PATH_MARKERS[0]}/x'\n", encoding="utf-8")
    home.write_text(f"ROOT = {LOCAL_PATH_MARKERS[1]})\n", encoding="utf-8")
    assert files_with_local_paths(tmp_path, [clean, laptop, home]) == {
        "tests/test_laptop.py",
        "tests/unit/test_home.py",
    }
