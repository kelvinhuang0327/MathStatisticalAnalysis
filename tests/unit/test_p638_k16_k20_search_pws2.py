"""Checks for the PWS2 Power Lotto K16-K20 search (pure combinatorics)."""

from __future__ import annotations

import json
import shutil
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from typing import Any, cast

import pytest

from lottolab.application.other_lottery_layout_search import BestKnown, PowerTicket
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.power_lotto_searched_layouts_r2 import current_best_power
from lottolab.application.power_lotto_searched_layouts_r5 import POWER_LAYOUTS_R5
from lottolab.research import p638_fast_exact_eval as pwf
from lottolab.research import p638_k16_k20_search_pws2 as pws2
from lottolab.research.p638_k10_k20_anneal_search_r3 import exact_losing_outcomes, layout_digest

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


def test_catalog_matches_improved_rows_and_stays_monotone() -> None:
    data = cast(dict[str, Any], json.loads(pws2.RESULT_PATH.read_text(encoding="utf-8")))
    improved = {int(r["K"]): r for r in data["results"] if r["status"] == "IMPROVED"}
    assert set(POWER_LAYOUTS_R5) == set(improved) == set(data["improved_k"])
    for k, (tickets, prob) in POWER_LAYOUTS_R5.items():
        row = improved[k]
        assert layout_digest(tickets) == row["layout_sha256"]
        assert prob == Fraction(row["new_probability"]) == exact_power_success(tickets)
        assert row["exact_counts"]["fast_tables"] == row["exact_counts"]["python_bitset"]
        assert row["exact_counts"]["helper_direct"] == row["exact_counts"]["python_bitset"]
        best = current_best_power(k)
        assert best is not None and best.tickets == tickets and best.source == "search-pws2"
    probs = [cast(BestKnown[PowerTicket], current_best_power(k)).probability for k in range(1, 21)]
    assert all(a < b for a, b in pairwise(probs))


def test_k20_replay_summary_on_synthetic_draws() -> None:
    from lottolab.domain.draws import Draw, LotteryType
    from lottolab.research.p638_k20_pws2_replay import summarize

    (nums, zone), *_ = POWER_LAYOUTS_R5[20][0]
    draws = [
        Draw(LotteryType.POWER_LOTTO, "113000001", nums, zone),
        Draw(LotteryType.POWER_LOTTO, "113000002", (1, 2, 3, 4, 5, 6), 1),
    ]
    report = summarize(draws)
    pws2_row = report["results"]["pws2"]
    assert pws2_row["evaluated_periods"] == 2
    assert pws2_row["success_periods"] >= 1
    assert report["success_period_difference_pws2_minus_r3"] == (
        pws2_row["success_periods"] - report["results"]["r3"]["success_periods"]
    )
