"""Exact structural checks for the PWS1 Power Lotto K=10..20 R3 SA certificate."""

from __future__ import annotations

import json
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import pytest

from lottolab.application.layout_win_probability import layout_ceiling
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.power_lotto_searched_layouts_r2 import current_best_power
from lottolab.application.power_lotto_searched_layouts_r3 import POWER_LAYOUTS_R3
from lottolab.application.power_lotto_searched_layouts_r4 import POWER_LAYOUTS_R4
from lottolab.application.power_lotto_searched_layouts_r5 import POWER_LAYOUTS_R5
from lottolab.research import p638_k10_k20_anneal_search_r3 as r3


def _certificate() -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(r3.CERTIFICATE_PATH.read_text(encoding="utf-8")))


def test_certificate_metadata_and_no_local_paths() -> None:
    raw = r3.CERTIFICATE_PATH.read_bytes()
    assert b"/Users/" not in raw
    cert = _certificate()
    assert cert["lottery_type"] == "POWER_LOTTO"
    assert cert["outcomes"] == r3.OUTCOMES == 22_085_448
    assert cert["draw_data_used"] is False
    assert cert["claim"] == "best_known_not_proven_optimal"
    assert cert["helper_source_sha256"] == r3.source_stamp()
    rows = cast(list[dict[str, Any]], cert["results"])
    assert [int(r["K"]) for r in rows] == list(range(10, 21))

    prev_prob = Fraction(0)
    improved_ks: list[int] = []
    for row in rows:
        k = int(row["K"])
        assert row["proven_optimal"] is False
        tickets = r3.canonical(
            tuple((tuple(int(n) for n in t["zone1"]), int(t["zone2"])) for t in row["tickets"])
        )
        assert len(tickets) == k
        assert r3.layout_digest(tickets) == row["layout_sha256"]
        py_loss = r3.exact_losing_outcomes(tickets)
        assert py_loss == int(row["losing_outcomes"])
        prob = Fraction(r3.OUTCOMES - py_loss, r3.OUTCOMES)
        assert prob == Fraction(str(row["probability"])) == exact_power_success(tickets)
        assert prob > prev_prob
        prev_prob = prob
        assert prob >= Fraction(str(row["baseline_probability"]))
        ceiling, _ = layout_ceiling("POWER_LOTTO", k)
        if ceiling is not None:
            assert prob <= ceiling
        if row["status"] == "IMPROVED":
            improved_ks.append(k)
            assert POWER_LAYOUTS_R3[k] == (tickets, prob)
        else:
            assert k not in POWER_LAYOUTS_R3
        best = current_best_power(k)
        assert best is not None
        if k in POWER_LAYOUTS_R5:  # superseded by the PWS2 search
            assert best.probability == POWER_LAYOUTS_R5[k][1] > prob
        else:
            assert best.probability == prob

        search = cast(dict[str, Any], row["search"])
        assert search["draw_data_used_for_selection"] is False
        assert search["round_recheck_mismatches"] == 0
        assert float(search["total_cpu_seconds"]) >= r3.MIN_CPU_SECONDS_PER_K
        assert len(cast(list[Any], search["seed_groups"])) >= r3.MIN_SEEDS_PER_K
        assert int(search["random_balanced_starts"]) >= r3.MIN_RANDOM_BALANCED_STARTS
        assert len(cast(list[Any], search["zone_allocations_compared"])) >= r3.MIN_ZONE_ALLOCATIONS

    assert improved_ks == cert["improved_k"]
    assert cert["improved_count"] == len(improved_ks)


def test_certificate_check_command_and_c_helper_smoke(tmp_path: Path) -> None:
    if shutil.which("cc") is None:
        pytest.skip("no C compiler (cc) available to verify the C helper")
    assert r3.check_certificate() == []

    # Fast 1-second stdout-only smoke test confirming zero incremental drift.
    binary = r3.compile_helper(tmp_path)
    cert = _certificate()
    k10 = cast(dict[str, Any], cert["results"][0])
    layout = r3.canonical(
        tuple((tuple(int(n) for n in t["zone1"]), int(t["zone2"])) for t in k10["tickets"])
    )
    start_file = tmp_path / "k10.start.txt"
    start_file.write_text(r3.format_layout_text(layout), encoding="utf-8")
    done = subprocess.run(
        [str(binary), "search", "10", str(start_file), "1.0", "77", "-", "fixed"],
        stdin=subprocess.DEVNULL,
        check=True,
        capture_output=True,
        text=True,
    )
    summary = cast(dict[str, Any], json.loads(done.stdout.strip().splitlines()[-1]))
    assert summary["round_recheck_mismatches"] == 0
    assert summary["final_full_loss"] == summary["best_loss"]
    tickets = r3.canonical(
        tuple((tuple(int(n) for n in t[0]), int(t[1])) for t in summary["tickets"])
    )
    assert r3.exact_losing_outcomes(tickets) == summary["best_loss"]


def test_r4_has_exact_legal_layouts_for_21_through_24_tickets() -> None:
    assert set(POWER_LAYOUTS_R4) == set(range(21, 25))
    for ticket_count, (tickets, recorded_probability) in POWER_LAYOUTS_R4.items():
        assert len(tickets) == ticket_count
        assert len(set(tickets)) == ticket_count
        assert all(len(main) == 6 and len(set(main)) == 6 for main, _zone in tickets)
        assert all(1 <= number <= 38 for main, _zone in tickets for number in main)
        assert all(1 <= zone <= 8 for _main, zone in tickets)
        assert exact_power_success(tickets) == recorded_probability


def test_power_best_known_probability_does_not_drop_from_20_through_25() -> None:
    values = [current_best_power(ticket_count) for ticket_count in range(20, 26)]
    assert all(value is not None for value in values)
    probabilities = [value.probability for value in values if value is not None]
    assert probabilities == sorted(probabilities)
