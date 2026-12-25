"""Checks for the PWS2 Power Lotto K16-K20 search (pure combinatorics)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from lottolab.research import p638_fast_exact_eval as pwf
from lottolab.research import p638_k16_k20_search_pws2 as pws2
from lottolab.research.p638_k10_k20_anneal_search_r3 import exact_losing_outcomes

needs_cc = pytest.mark.skipif(shutil.which("cc") is None, reason="no C compiler (cc)")


def test_new_starts_are_legal_and_seeded() -> None:
    for k in (16, 20):
        for index, (variant, _cpu) in enumerate(pws2.RUNS):
            seed = pws2.run_seed(k, index)
            layout = pws2.start_layout(k, variant, seed)
            assert len(layout) == k
            assert layout == pws2.start_layout(k, variant, seed)
        hist = sorted((z for _, z in pws2.start_layout(k, "greedy", 1)), key=int)
        counts = [hist.count(z) for z in range(1, 9)]
        assert max(counts) - min(counts) <= 1


def test_budget_per_k() -> None:
    assert sum(cpu for _, cpu in pws2.RUNS) <= pws2.MAX_CPU_SECONDS_PER_K
    assert len(pws2.RUNS) >= 3


@needs_cc
def test_fast_tables_match_full_enumeration_k16_k20(tmp_path: Path) -> None:
    binary = pwf.compile_helper(tmp_path)
    for k in pws2.K_VALUES:
        layout = pwf.current_layout(k)
        table, direct = pwf.table_and_direct(binary, layout, tmp_path)
        assert table == direct == exact_losing_outcomes(layout)


def test_recorded_results_check() -> None:
    assert pws2.check_results() == []
