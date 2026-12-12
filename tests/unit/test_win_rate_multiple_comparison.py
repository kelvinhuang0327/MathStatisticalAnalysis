"""Multiple-comparison report on packaged strategy records (plan task B2)."""

from __future__ import annotations

import json
from fractions import Fraction

import pytest
from tools import msa_multiple_comparison_report as cli

from lottolab.application.biglotto_multi_ticket_records import B649HistoryWindow
from lottolab.application.win_rate_multiple_comparison import (
    StrategyWinRate,
    baseline_probability,
    benjamini_hochberg_adjust,
    collect_win_rates,
    compare_against_baseline,
    holm_adjust,
    summarize,
)
from lottolab.application.win_rate_reliability import binomial_upper_tail
from lottolab.infrastructure.biglotto_multi_ticket_record_reader import (
    PackagedB649MultiTicketRecordReader,
)

P_VALUES = (0.01, 0.04, 0.03, 0.005)


def test_holm_matches_hand_computation() -> None:
    # Sorted: 0.005*4=0.02, 0.01*3=0.03, 0.03*2=0.06, max(0.06, 0.04*1)=0.06.
    assert holm_adjust(P_VALUES) == pytest.approx((0.03, 0.06, 0.06, 0.02))
    assert holm_adjust([]) == ()
    assert holm_adjust([0.9, 0.8]) == (1.0, 1.0)


def test_benjamini_hochberg_matches_hand_computation() -> None:
    # Ranks 1..4 of 0.005, 0.01, 0.03, 0.04 -> 0.02, 0.02, 0.04, 0.04.
    assert benjamini_hochberg_adjust(P_VALUES) == pytest.approx((0.02, 0.04, 0.04, 0.02))
    assert benjamini_hochberg_adjust([]) == ()


def test_binomial_upper_tail_edges() -> None:
    assert binomial_upper_tail(0, 10, 0.3) == 1.0
    assert binomial_upper_tail(11, 10, 0.3) == 0.0
    assert binomial_upper_tail(10, 10, 0.5) == pytest.approx(0.5**10)


def test_baselines_are_exact_any_prize_probabilities() -> None:
    assert baseline_probability("random", 1) == Fraction(7729, 249711)
    assert baseline_probability("best_known_layout", 10) == Fraction(536005, 1827672)
    assert baseline_probability("best_known_layout", 55) is None


def test_entries_without_a_known_layout_are_left_out_of_that_family() -> None:
    entries = (
        StrategyWinRate("a", "statistical", 10, 600, 2000),
        StrategyWinRate("b", "statistical", 55, 800, 2000),
    )
    random_results = compare_against_baseline(entries, "random")
    layout_results = compare_against_baseline(entries, "best_known_layout")
    assert [item.entry.strategy_id for item in random_results] == ["a", "b"]
    assert [item.entry.strategy_id for item in layout_results] == ["a"]
    assert summarize(()) is None


def test_packaged_records_show_no_strategy_survives_correction() -> None:
    entries = collect_win_rates(PackagedB649MultiTicketRecordReader().read())
    assert len(entries) == 532
    assert {entry.ticket_count for entry in entries} == {5, 10, 15, 20}
    random_summary = summarize(compare_against_baseline(entries, "random"))
    layout_summary = summarize(compare_against_baseline(entries, "best_known_layout"))
    assert random_summary is not None and layout_summary is not None
    assert (random_summary.tests, random_summary.raw_significant) == (532, 15)
    assert (random_summary.holm_significant, random_summary.bh_significant) == (0, 0)
    with_layout = sum(
        baseline_probability("best_known_layout", entry.ticket_count) is not None
        for entry in entries
    )
    assert with_layout in {399, 532}
    assert (layout_summary.tests, layout_summary.raw_significant) == (with_layout, 1)
    assert (layout_summary.holm_significant, layout_summary.bh_significant) == (0, 0)


def test_cli_prints_json_and_table(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--top", "2"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["window"] == B649HistoryWindow.FULL.value
    assert [item["baseline"] for item in payload["summaries"]] == ["random", "best_known_layout"]
    assert len(payload["summaries"][0]["best"]) == 2
    assert cli.main(["--window", "RECENT_750", "--table"]) == 0
    assert "Holm" in capsys.readouterr().out
    assert cli.main(["--alpha", "1.5"]) == 2
