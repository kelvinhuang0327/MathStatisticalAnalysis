from __future__ import annotations

import json
import sqlite3
from fractions import Fraction
from math import comb
from pathlib import Path

import pytest
from tools.b1_539_power_replay_report import (
    Cell,
    Lottery,
    StrategyInfo,
    _poisson_binomial_upper_tail_fast,  # pyright: ignore[reportPrivateUsage]
    build_report,
    exact_ticket_set_probability,
    iid_baseline,
    iid_single_ticket_probability,
    load_cells,
    poisson_binomial_upper_tail,
    ticket_set_wins,
    ticket_wins,
)


def test_iid_single_ticket_probabilities_match_prize_rules() -> None:
    assert iid_single_ticket_probability("DAILY_539") == Fraction(65621, 575757)
    total = comb(38, 6)
    three_plus = sum(comb(6, m) * comb(32, 6 - m) for m in range(3, 7))
    one_or_two = comb(6, 1) * comb(32, 5) + comb(6, 2) * comb(32, 4)
    assert iid_single_ticket_probability("POWER_LOTTO") == Fraction(
        8 * three_plus + one_or_two, 8 * total
    )
    single = iid_single_ticket_probability("DAILY_539")
    assert iid_baseline("DAILY_539", 1) == single
    assert iid_baseline("DAILY_539", 3) == 1 - (1 - single) ** 3
    with pytest.raises(ValueError):
        iid_baseline("DAILY_539", 0)


def test_single_ticket_exact_probability_equals_iid_baseline() -> None:
    assert exact_ticket_set_probability("DAILY_539", [((1, 2, 3, 4, 5), None)]) == pytest.approx(
        float(iid_single_ticket_probability("DAILY_539"))
    )
    assert exact_ticket_set_probability("POWER_LOTTO", [((1, 2, 3, 4, 5, 6), 1)]) == pytest.approx(
        float(iid_single_ticket_probability("POWER_LOTTO"))
    )


def test_ticket_win_rules_include_general_prize() -> None:
    assert ticket_wins("DAILY_539", ((1, 2, 3, 4, 5), None), (1, 2, 30, 31, 32), None)
    assert not ticket_wins("DAILY_539", ((1, 2, 3, 4, 5), None), (1, 20, 30, 31, 32), None)
    power = ((1, 2, 3, 4, 5, 6), 7)
    assert ticket_wins("POWER_LOTTO", power, (1, 2, 3, 30, 31, 32), 1)
    assert ticket_wins("POWER_LOTTO", power, (1, 20, 21, 30, 31, 32), 7)
    assert not ticket_wins("POWER_LOTTO", power, (1, 2, 21, 30, 31, 32), 1)
    assert not ticket_wins("POWER_LOTTO", power, (20, 21, 22, 30, 31, 32), 7)
    assert ticket_set_wins(
        "DAILY_539",
        [((1, 2, 3, 4, 5), None), ((6, 7, 8, 9, 10), None)],
        (6, 7, 30, 31, 32),
        None,
    )


def test_poisson_binomial_tail_matches_binomial_and_fast_path() -> None:
    n, p = 12, 0.3
    for observed in (0, 1, 4, 12, 13):
        expected = sum(comb(n, k) * p**k * (1 - p) ** (n - k) for k in range(observed, n + 1))
        assert poisson_binomial_upper_tail([p] * n, observed) == pytest.approx(expected)
    probabilities = [0.1, 0.25, 0.5, 0.05, 0.9, 0.33]
    for observed in range(len(probabilities) + 2):
        assert _poisson_binomial_upper_tail_fast(probabilities, observed) == pytest.approx(
            poisson_binomial_upper_tail(probabilities, observed)
        )


def _cell(
    strategy_id: str,
    draw: int,
    status: str = "COMPLETE",
    tickets: tuple[tuple[int, ...], ...] = (),
    winning: tuple[int, ...] = (1, 2, 30, 31, 32),
    recorded: bool | None = None,
) -> Cell:
    return Cell(
        lottery="DAILY_539",
        strategy_id=strategy_id,
        strategy_version="v1+layout_v1" if strategy_id.endswith("_layout") else "v1",
        target_draw_id=str(draw),
        status=status,
        tickets=tuple((ticket, None) for ticket in tickets),
        winning_main=winning,
        recorded_success=recorded,
    )


def _inventory() -> dict[Lottery, dict[str, StrategyInfo]]:
    return {
        "DAILY_539": {
            "single": StrategyInfo("single", "v1", 1),
            "pair": StrategyInfo("pair", "v1", 2),
            "pair_layout": StrategyInfo("pair_layout", "v1+layout_v1", 2),
        }
    }


def test_build_report_counts_warmup_missing_and_pairs() -> None:
    winning_pair = ((1, 2, 3, 4, 5), (6, 7, 8, 9, 10))
    losing_pair = ((3, 4, 5, 6, 7), (8, 9, 10, 11, 12))
    layout_pair = ((1, 3, 4, 5, 6), (2, 7, 8, 9, 10))
    cells = [
        _cell("pair", 1, status="NOT_ELIGIBLE"),
        _cell("pair_layout", 1, status="NOT_ELIGIBLE"),
        _cell("pair", 2, tickets=winning_pair, recorded=True),
        _cell("pair_layout", 2, tickets=layout_pair, recorded=False),
        _cell("pair", 3, tickets=losing_pair),
        _cell("pair_layout", 3, status="FAILED"),
        _cell("single", 2, tickets=((1, 2, 3, 4, 5),)),
        _cell("single", 3, tickets=((1, 2, 3, 4, 5),)),
        _cell("single", 3, tickets=((1, 2, 3, 4, 5),)),
        _cell("other", 3, tickets=((1, 2, 3, 4, 5),)),
    ]
    report = build_report(cells, _inventory(), exact_tail=False)
    assert report["duplicate_cells"] == 1
    assert report["unknown_cells"] == {"DAILY_539:other:v1": 1}
    section = report["lotteries"]["DAILY_539"]
    assert section["strategy_count"] == {"original": 2, "structural": 1}
    assert section["warmup_excluded_cells"] == 2
    assert section["missing_cells"] == 1
    # The layout splits 1 and 2 across tickets, so its period-2 loss matches the record.
    assert section["recount_mismatches"] == 0
    rows = {row["strategy_id"]: row for row in section["strategies"]}
    assert rows["pair"]["evaluated"] == 2
    assert rows["pair"]["wins"] == 1
    assert rows["pair"]["warmup_excluded"] == 1
    assert rows["pair_layout"]["missing_by_status"] == {"FAILED": 1}
    assert rows["single"]["structural_gain_pp"] == pytest.approx(0.0)
    assert all("holm_p" in row for row in rows.values())
    paired = {entry["k"]: entry for entry in section["paired_by_k"]}
    assert paired[2]["original"]["evaluated"] == 1
    assert paired[2]["structural"]["evaluated"] == 1
    assert paired[1]["original"] == paired[1]["structural"]
    expected = exact_ticket_set_probability(
        "DAILY_539", [(ticket, None) for ticket in winning_pair]
    )
    assert paired[2]["original"]["exact_expected_rate"] == pytest.approx(expected)
    assert section["headline_paired"]["k_ge_2"]["original"]["wins"] == 1


def test_build_report_flags_recorded_success_mismatch() -> None:
    cells = [_cell("single", 5, tickets=((1, 2, 3, 4, 5),), recorded=False)]
    report = build_report(cells, _inventory(), exact_tail=False)
    assert report["lotteries"]["DAILY_539"]["recount_mismatches"] == 1


def test_load_cells_reads_stage_payloads(tmp_path: Path) -> None:
    database = tmp_path / "stage.sqlite3"
    connection = sqlite3.connect(database)
    connection.execute("CREATE TABLE replay_backfill_cells (lottery_type TEXT, payload_json TEXT)")
    payload = {
        "strategy_id": "power_pair",
        "strategy_version": "v1",
        "target_draw_id": "114000001",
        "execution_status": "COMPLETE",
        "predicted_tickets": [
            {"main_numbers": [1, 2, 3, 4, 5, 6], "special_number": 2, "ticket_position": 1}
        ],
        "winning_numbers": {"main_numbers": [1, 9, 10, 11, 12, 13], "special_number": 2},
        "combination_success": True,
    }
    connection.execute(
        "INSERT INTO replay_backfill_cells VALUES (?, ?)", ("POWER_LOTTO", json.dumps(payload))
    )
    connection.execute(
        "INSERT INTO replay_backfill_cells VALUES (?, ?)", ("BIG_LOTTO", json.dumps(payload))
    )
    connection.commit()
    connection.close()
    cells = list(load_cells([database], ["POWER_LOTTO"]))
    assert len(cells) == 1
    cell = cells[0]
    assert cell.tickets == (((1, 2, 3, 4, 5, 6), 2),)
    assert cell.winning_special == 2
    assert ticket_set_wins("POWER_LOTTO", cell.tickets, cell.winning_main, cell.winning_special)
