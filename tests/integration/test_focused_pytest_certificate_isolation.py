"""Exercise real certificate collection with another imported research module."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_certificate_is_collected_separately_from_other_research_tests() -> None:
    environment = dict(os.environ)
    environment.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(
        [
            str(ROOT / "tools/run_focused_pytest.sh"),
            "tests/unit/test_b649_accepted_ab_pair_composition_r1.py",
            "tests/unit/test_b649_min_s2_bonf5_tied_owners_cert_r1.py"
            "::test_source_identity_status_and_model",
            "-k",
            "test_source_identity_status_and_model",
            "-q",
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert "deselected" in result.stdout
    assert result.stdout.count("MSA_PYTEST_PROCESS=") == 2
    kept_lines = [
        line for line in result.stdout.splitlines() if line.startswith("MSA_PYTEST_BASETEMP_KEPT=")
    ]
    assert len(kept_lines) == 1
    kept_basetemp = Path(kept_lines[0].partition("=")[2])
    assert kept_basetemp.is_dir()


def test_t249_certificate_keeps_its_exact_research_source_closure() -> None:
    environment = dict(os.environ)
    environment.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(
        [
            str(ROOT / "tools/run_focused_pytest.sh"),
            "tests/unit/test_b649_min_s2_t249_dual_profile_composition_r1.py::test_sealed_result_reproduces",
            "-q",
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert "loaded research source closure differs" not in result.stdout + result.stderr
