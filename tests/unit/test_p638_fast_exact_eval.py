"""Exactness checks for the PWF Power Lotto fast incremental objective."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from lottolab.research import p638_fast_exact_eval as pwf
from lottolab.research.p638_k10_k20_anneal_search_r3 import exact_losing_outcomes

pytestmark = pytest.mark.skipif(shutil.which("cc") is None, reason="no C compiler (cc)")


def test_direct_count_matches_python_exact(tmp_path: Path) -> None:
    binary = pwf.compile_helper(tmp_path)
    for k in (10, 15):
        layout = pwf.current_layout(k)
        assert pwf.verify(binary, layout, tmp_path) == exact_losing_outcomes(layout)


def test_incremental_deltas_match_full_recount(tmp_path: Path) -> None:
    binary = pwf.compile_helper(tmp_path)
    summary = pwf.selftest(binary, pwf.current_layout(11), 12, 7, tmp_path)
    assert summary["mismatches"] == 0
    assert summary["number_moves"] > 0


def test_tabu_smoke_keeps_exact_best(tmp_path: Path) -> None:
    binary = pwf.compile_helper(tmp_path)
    start = pwf.current_layout(10)
    summary, best = pwf.tabu(binary, start, 1.5, 3, tmp_path)
    assert summary["recheck_mismatches"] == 0
    assert summary["final_full_loss"] == summary["best_loss"] <= summary["start_loss"]
    assert exact_losing_outcomes(best) == summary["best_loss"]


def test_recorded_results_check() -> None:
    assert pwf.check_results() == []
