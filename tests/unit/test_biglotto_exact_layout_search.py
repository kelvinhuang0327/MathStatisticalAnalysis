from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, exact_win_probability

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "tools" / "biglotto_exact_layout_search.c"
TICKETS = ((1, 2, 3, 4, 5, 6), (7, 8, 9, 10, 11, 12))


def _compile_search(tmp_path: Path) -> Path:
    if shutil.which("clang") is None:
        pytest.skip("clang is not installed; C search self-check cannot run")
    binary = tmp_path / "biglotto-exact-search"
    subprocess.run(
        ["clang", "-O3", "-Wall", "-Wextra", "-Werror", "-o", str(binary), str(SOURCE), "-lm"],
        check=True,
    )
    return binary


def _command(binary: Path, *extra: str) -> list[str]:
    return [
        "nice",
        "-n",
        "15",
        str(binary),
        "self-check",
        str(len(TICKETS)),
        "771",
        "8",
        *(str(number) for ticket in TICKETS for number in ticket),
        *extra,
    ]


def test_exact_delta_matches_full_recount(tmp_path: Path) -> None:
    binary = _compile_search(tmp_path)
    result = subprocess.run(_command(binary), text=True, capture_output=True, check=True)
    probability = exact_win_probability(TICKETS, OFFICIAL_ANY_PRIZE)
    expected_losing_sets = 85_900_584 * (1 - probability)
    assert expected_losing_sets.denominator == 1
    assert f"start={int(expected_losing_sets)}" in result.stdout
    assert "SELF_CHECK_PASS" in result.stdout
    assert "diff=0" in result.stdout


def test_self_check_rejects_a_corrupted_increment(tmp_path: Path) -> None:
    binary = _compile_search(tmp_path)
    result = subprocess.run(
        _command(binary, "--inject-delta-error"),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "SELF_CHECK_FAIL" in result.stdout
