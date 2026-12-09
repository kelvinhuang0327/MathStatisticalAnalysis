from __future__ import annotations

import subprocess
import sys

from tools.msa_sync_draws import Draw, compare


def test_compare_lists_missing_and_detects_conflicting_draws() -> None:
    first = Draw("2026-12-01", (1, 2, 3, 4, 5, 6), (7,))
    second = Draw("2026-12-08", (2, 3, 4, 5, 6, 8), (9,))
    source = {("BIG_LOTTO", "1"): first, ("BIG_LOTTO", "2"): second}
    target = {("BIG_LOTTO", "1"): Draw("2026-12-02", first.main, first.special)}
    missing, conflicts = compare(source, target, ("BIG_LOTTO",))
    assert missing == [(("BIG_LOTTO", "2"), second)]
    assert len(conflicts) == 1
    assert "BIG_LOTTO 1" in conflicts[0]


def test_execute_refuses_noninteractive_terminal() -> None:
    result = subprocess.run(
        [sys.executable, "tools/msa_sync_draws.py", "--execute"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0
    assert "requires an interactive terminal" in result.stderr
