from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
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
    reaggregate_report,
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
    assert 1 not in paired
    assert section["k1_baseline"]["original"]["evaluated"] == 2
    assert "structural" not in section["k1_baseline"]
    expected = exact_ticket_set_probability(
        "DAILY_539", [(ticket, None) for ticket in winning_pair]
    )
    assert paired[2]["original"]["exact_expected_rate"] == pytest.approx(expected)
    assert section["headline_paired"]["k_ge_2"]["original"]["wins"] == 1


WIN = ((1, 2, 3, 4, 5), (6, 7, 8, 9, 10))
LOSS = ((3, 4, 5, 6, 7), (8, 9, 10, 11, 12))


def test_unconfigured_parent_is_unchanged_only_in_inventory() -> None:
    inventory = _inventory()
    inventory["DAILY_539"]["plain"] = StrategyInfo("plain", "v1", 2)
    cells = [
        _cell("plain", 1, tickets=WIN),
        _cell("pair", 1, tickets=LOSS),
        _cell("pair_layout", 1, tickets=WIN),
        _cell("single", 1, tickets=WIN[:1]),
    ]
    section = build_report(cells, inventory, exact_tail=False)["lotteries"]["DAILY_539"]
    paired = section["headline_paired"]["k_ge_2"]
    assert paired["original"]["evaluated"] == 1
    assert paired["original"]["wins"] == 0
    assert paired["structural"]["wins"] == 1
    assert paired["win_rate_delta_pp"] == 100
    assert paired["excluded"]["original_evaluated"] == 1
    assert paired["excluded"]["parents_by_reason"] == {"no_layout": 1}
    assert [p["structural_strategy_id"] for p in section["pairs"]] == ["pair_layout"]
    configured = section["headline_inventory"]["k_ge_2"]
    assert configured["original"]["evaluated"] == 2
    assert configured["original"]["wins"] == 1
    assert configured["as_configured"]["wins"] == 2
    assert configured["unchanged_periods"] == 1
    assert section["headline_inventory"]["all_k"]["original"]["evaluated"] == 3
    assert section["k1_baseline"]["original"]["wins"] == 1
    assert len(section["strategies"]) == 4
    assert all("holm_p" in row for row in section["strategies"])


def test_equal_counts_different_draws_have_no_rate() -> None:
    cells = [_cell("pair", 2, tickets=WIN), _cell("pair_layout", 3, tickets=WIN)]
    section = build_report(cells, _inventory(), exact_tail=False)["lotteries"]["DAILY_539"]
    assert not section["pairs"]
    paired = section["headline_paired"]["k_ge_2"]
    assert paired["included_parents"] == 0
    assert paired["win_rate_delta_pp"] is None
    for side in ("original", "structural"):
        assert paired[side] == {"evaluated": 0, "wins": 0}
        assert paired["excluded"][f"{side}_evaluated"] == 1
    assert section["pair_exclusions"][-1]["draw_ids_by_reason"] == {
        "original_only": ["2"],
        "structural_only": ["3"],
    }


@pytest.mark.parametrize(
    ("layout", "reason"),
    [
        (_cell("pair_layout", 2, tickets=WIN[:1]), "ticket_count_mismatch"),
        (_cell("pair_layout", 2, tickets=WIN, winning=(1, 2, 3, 4, 5)), "winning_numbers_mismatch"),
        (
            replace(_cell("pair_layout", 2, tickets=WIN), stake_units_per_ticket=2),
            "structural:unverified_stake",
        ),
        (
            replace(_cell("pair_layout", 2, tickets=WIN), stake_units_per_ticket=None),
            "structural:unverified_stake",
        ),
        (
            replace(_cell("pair_layout", 2, tickets=WIN), success_definition="OTHER"),
            "structural:unverified_win_rule",
        ),
        (_cell("pair_layout", 2, tickets=WIN, recorded=False), "structural:recount_mismatch"),
        (_cell("pair_layout", 2), "structural:missing_tickets"),
    ],
)
def test_unverifiable_draw_excluded_without_changing_strategy_scores(
    layout: Cell, reason: str
) -> None:
    cells = [_cell("pair", 2, tickets=WIN), layout]
    section = build_report(cells, _inventory(), exact_tail=False)["lotteries"]["DAILY_539"]
    assert section["pair_exclusions"][-1]["draw_ids_by_reason"] == {reason: ["2"]}
    assert not section["pairs"]
    assert section["headline_inventory"]["all_k"]["as_configured"]["evaluated"] == 0
    assert section["strategies"][1]["wins"] == 1
    assert section["strategies"][2]["evaluated"] == int(bool(layout.tickets))


def test_only_comparable_intersection_survives_asymmetric_gaps() -> None:
    cells = [
        _cell("pair", 1, "NOT_ELIGIBLE"),
        _cell("pair_layout", 1, "NOT_ELIGIBLE"),
        _cell("pair", 2, "TYPED_CLOSURE"),
        _cell("pair_layout", 2, tickets=WIN),
        _cell("pair", 3, tickets=LOSS),
        _cell("pair_layout", 3, "FAILED"),
        _cell("pair", 4, tickets=WIN),
        _cell("pair_layout", 4, tickets=LOSS),
        _cell("pair", 5, tickets=LOSS),
        _cell("pair", 5, tickets=WIN),
        _cell("pair_layout", 5, tickets=WIN),
    ]
    section = build_report(cells, _inventory(), exact_tail=False)["lotteries"]["DAILY_539"]
    paired = section["headline_paired"]["k_ge_2"]
    assert paired["excluded"] == {
        "parents_by_reason": {"excluded_draws": 1},
        "original_evaluated": 2,
        "structural_evaluated": 2,
        "original_statuses": {"NOT_ELIGIBLE": 1, "TYPED_CLOSURE": 1},
        "structural_statuses": {"NOT_ELIGIBLE": 1, "FAILED": 1},
    }
    assert section["pair_exclusions"][-1]["draw_ids_by_reason"] == {
        "original:NOT_ELIGIBLE, structural:NOT_ELIGIBLE": ["1"],
        "original:TYPED_CLOSURE": ["2"],
        "structural:FAILED": ["3"],
        "original:duplicate": ["5"],
    }
    assert section["pairs"][0]["common_periods"] == 1
    for role, wins in (("original", 1), ("structural", 0)):
        stats = paired[role]
        assert stats["evaluated"] == 1
        assert stats["wins"] == stats["win_rate"] == wins
        assert stats["iid_random_rate"] == pytest.approx(float(iid_baseline("DAILY_539", 2)))
        assert stats["structural_gain_pp"] == pytest.approx(
            100 * (stats["exact_expected_rate"] - stats["iid_random_rate"])
        )
        assert stats["predictive_gain_pp"] == pytest.approx(
            100 * (wins - stats["exact_expected_rate"])
        )


def test_layout_from_another_lottery_cannot_be_paired() -> None:
    inventory = _inventory()
    inventory["POWER_LOTTO"] = {"pair_layout": inventory["DAILY_539"].pop("pair_layout")}
    layout = replace(
        _cell("pair_layout", 1),
        lottery="POWER_LOTTO",
        tickets=(((1, 2, 3, 4, 5, 6), 1), ((7, 8, 9, 10, 11, 12), 2)),
        winning_main=(1, 2, 3, 4, 5, 6),
        winning_special=1,
    )
    sections = build_report([_cell("pair", 1, tickets=WIN), layout], inventory, exact_tail=False)[
        "lotteries"
    ]
    assert all(not s["pairs"] for s in sections.values())
    assert sections["POWER_LOTTO"]["orphan_layouts"] == ["pair_layout"]
    assert sections["DAILY_539"]["pair_exclusions"][-1]["reason"] == "no_layout"


def test_saved_intersection_is_required_and_does_not_retest_strategies() -> None:
    cells = [
        _cell("pair", 1, tickets=LOSS),
        _cell("pair_layout", 1, tickets=WIN),
        _cell("single", 1, tickets=WIN[:1]),
    ]
    report = build_report(cells, _inventory(), exact_tail=False)
    report["stage_databases"] = [{"path": "not-opened", "sha256": "unchanged"}]
    section = report["lotteries"]["DAILY_539"]
    # The legacy self-pair must not become a layout even if its totals look real.
    section["pairs"].append(
        {
            **section["pairs"][0],
            "original_strategy_id": "single",
            "structural_strategy_id": None,
            "declared_k": 1,
        }
    )
    before = json.loads(json.dumps(report))
    updated = reaggregate_report(report)
    assert report == before
    assert updated["stage_databases"] == before["stage_databases"]
    assert updated["p_value"] == before["p_value"]
    saved = updated["lotteries"]["DAILY_539"]
    for key in ("strategies", "min_holm_p", "groups_by_actual_k", "headline_paired"):
        assert saved[key] == before["lotteries"]["DAILY_539"][key]
    assert saved["pairs"] == section["pairs"][:1]
    assert saved["headline_inventory"]["all_k"]["original"]["evaluated"] == 2
    for key, value, reason in (
        ("structural_strategy_id", None, "missing_pair_evidence"),
        ("common_periods", 0, "unverified_intersection"),
        ("original_wins", 1, "inconsistent_saved_totals"),
    ):
        damaged = json.loads(json.dumps(before))
        damaged["lotteries"]["DAILY_539"]["pairs"][0][key] = value
        result = reaggregate_report(damaged)["lotteries"]["DAILY_539"]
        assert not result["pairs"]
        assert result["pair_exclusions"][-1]["reason"] == reason
    section["strategies"][2]["actual_k_counts"] = {"1": 1}
    invalid = reaggregate_report(report)["lotteries"]["DAILY_539"]
    assert invalid["pair_exclusions"][-1]["reason"] == "unverified_ticket_count"
    assert not invalid["pairs"]
    report["success_definition"] = "unknown"
    with pytest.raises(ValueError, match="success definition"):
        reaggregate_report(report)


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
