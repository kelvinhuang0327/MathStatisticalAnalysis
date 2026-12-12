"""Tests must not read the real clock unless they are frozen below.

A test that reads ``datetime.now()``, ``date.today()`` or ``time.time()`` gets a
different answer every run. When the code under test turns that into a calendar
date, the test can fail only at certain hours: the b649 scheduler test failed
every night between 00:00 and 01:00 Taipei (16:00-17:00 UTC) until #625 pinned
its clock. Pass a fixed ``datetime`` (or inject a clock) instead.

The files below already call the real clock, nearly all for "N seconds ago"
stamps that do not cross a date. Their counts are frozen: they may go down but
must not go up, and no other test file may start calling the real clock.
``time.monotonic()`` and ``time.perf_counter()`` are allowed, since they only
measure durations. Calls are found with ``ast``, so a forbidden API named inside
a string (for example a list of banned calls) does not count.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
TESTS_ROOT = REPO_ROOT / "tests"

CLOCK_METHODS = frozenset({"now", "utcnow", "today"})
CLOCK_CLASSES = frozenset({"datetime", "date"})
TIME_FUNCTIONS = frozenset({"time", "time_ns"})

FROZEN_REAL_CLOCK_CALLS: dict[str, int] = {
    "tests/integration/test_b649_native_producer_service_roundtrip.py": 2,
    "tests/integration/test_b649_scheduler_native_v6_caller.py": 4,
    "tests/unit/test_b649_cutover_checkpoint.py": 1,
    "tests/unit/test_b649_protected_cutover.py": 3,
    "tests/unit/test_msa_delete.py": 12,
    "tests/unit/test_msa_run_guard.py": 2,
    "tests/unit/test_replay_missing_period_scan.py": 1,
    "tests/unit/test_run_expected_max_main_matches_exact_1exchange_ascent.py": 5,
    "tests/unit/test_task_execution_claim.py": 4,
}


def is_real_clock_call(node: ast.AST) -> bool:
    """True for ``datetime.now()``, ``dt.date.today()``, ``time.time()`` and the like."""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    method = node.func.attr
    owner = node.func.value
    if method in CLOCK_METHODS:
        if isinstance(owner, ast.Name) and owner.id in CLOCK_CLASSES:
            return True
        if isinstance(owner, ast.Attribute) and owner.attr in CLOCK_CLASSES:
            return True
    return method in TIME_FUNCTIONS and isinstance(owner, ast.Name) and owner.id == "time"


def real_clock_calls(root: Path, files: Iterable[Path]) -> dict[str, int]:
    """Return repo-relative POSIX path -> number of real-clock calls, for files with any."""
    counts: dict[str, int] = {}
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        count = sum(1 for node in ast.walk(tree) if is_real_clock_call(node))
        if count:
            counts[path.relative_to(root).as_posix()] = count
    return counts


def _test_python_files() -> list[Path]:
    return sorted(TESTS_ROOT.rglob("*.py"))


def test_no_test_adds_real_clock_calls() -> None:
    found = real_clock_calls(REPO_ROOT, _test_python_files())
    grown = {
        path: count
        for path, count in sorted(found.items())
        if count > FROZEN_REAL_CLOCK_CALLS.get(path, 0)
    }
    assert not grown, (
        "These test files call the real clock (datetime.now, date.today, time.time) "
        "more than allowed; pass a fixed datetime or inject a clock instead: "
        f"{grown} (allowed: "
        f"{ {path: FROZEN_REAL_CLOCK_CALLS.get(path, 0) for path in grown} })"
    )


def test_frozen_counts_are_not_stale() -> None:
    found = real_clock_calls(REPO_ROOT, _test_python_files())
    stale = {
        path: found.get(path, 0)
        for path, allowed in sorted(FROZEN_REAL_CLOCK_CALLS.items())
        if found.get(path, 0) < allowed
    }
    assert not stale, f"Lower these counts in FROZEN_REAL_CLOCK_CALLS to: {stale}"


def test_scanner_finds_clock_calls_and_ignores_strings(tmp_path: Path) -> None:
    sample = tmp_path / "tests" / "unit" / "test_sample.py"
    sample.parent.mkdir(parents=True)
    sample.write_text(
        "import datetime as dt\n"
        "import time\n"
        "from datetime import date, datetime\n"
        "a = datetime.now()\n"
        "b = dt.datetime.now(dt.UTC)\n"
        "c = date.today()\n"
        "d = dt.date.today()\n"
        "e = time.time()\n"
        "f = datetime.utcnow()\n"
        "ok1 = time.monotonic()\n"
        "ok2 = time.perf_counter()\n"
        "ok3 = 'datetime.now('\n"
        "ok4 = datetime(2026, 12, 11, tzinfo=dt.UTC)\n",
        encoding="utf-8",
    )
    clean = tmp_path / "tests" / "test_clean.py"
    clean.write_text("FIXED = '2026-12-11'\n", encoding="utf-8")
    assert real_clock_calls(tmp_path, [sample, clean]) == {"tests/unit/test_sample.py": 6}
