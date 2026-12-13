"""Independent oracle and geometry invariants for formal ranking gains."""

import json
import random
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from lottolab.application import replay_official_ranking as ranking
from lottolab.research.b649_official_ranked_prize_exact import evaluate_portfolio

ORACLE = Path(__file__).parents[1] / "fixtures/ranking_two_columns/oracle.json"


def test_daily_539_preserves_prechange_aggregate_and_adds_exact_gains() -> None:
    fixture = json.loads((ORACLE.parent / "daily_539_baseline.json").read_text())
    rows = ranking.aggregate_ranking("DAILY_539", "FULL", fixture["targets"], fixture["cells"], {})
    assert len(rows) == len(fixture["rows"]) == 1
    exact = ranking.single_ticket_probability("DAILY_539")
    assert exact is not None
    row = rows[0]
    assert (
        row["exact_expectation"],
        row["structural_gain"],
        row["predictive_gain"],
    ) == (float(exact), 0.0, float(1 - exact))
    gain_keys = ("exact_expectation", "structural_gain", "predictive_gain")
    assert (row["merged_into"], row["zero_predictive_gain"]) == (None, False)
    disposition_keys = ("merged_into", "zero_predictive_gain")
    for key in (
        *gain_keys,
        *ranking.RELIABILITY_FIELDS,
        *disposition_keys,
        *ranking.STRUCTURAL_PAIRING_FIELDS,
    ):
        row.pop(key)
    assert rows == fixture["rows"]


def test_oracle_through_aggregate(monkeypatch: pytest.MonkeyPatch) -> None:
    oracle = json.loads(ORACLE.read_text())
    assert len(oracle["cells"]) == 100
    targets_by_id: dict[str, dict[str, Any]] = {}
    cells: list[dict[str, Any]] = []
    expected_by_strategy: dict[str, dict[str, Any]] = {
        s["strategy_id"]: s for s in oracle["summaries"]
    }
    expected_cell: dict[tuple[str, str], dict[str, Any]] = {}
    for source in oracle["cells"]:
        draw_id = source["target_draw_id"]
        expected_cell[(source["strategy_id"], draw_id)] = source
        targets_by_id[draw_id] = {
            "run_id": oracle["run_id"],
            "target_draw_id": draw_id,
            "target_draw_date": source["date"],
            "main": json.dumps(source["winning_main"]),
            "special": json.dumps(source["winning_special"]),
        }
        cells.append(
            {
                "run_id": oracle["run_id"],
                "target_draw_id": draw_id,
                "target_draw_date": source["date"],
                "strategy_id": source["strategy_id"],
                "strategy_version": "v1",
                "execution_version": "e1",
                "dataset_identity": "d1",
                "execution_status": "COMPLETE",
                "ticket_count": 2,
                "ticket_evidence_valid": True,
                "source_history_provenance_status": "VERIFIED",
                "tickets": [
                    (i, json.dumps(ticket), "[]") for i, ticket in enumerate(source["tickets"], 1)
                ],
            }
        )
    original = ranking.summarize_periods
    captured: list[tuple[list[ranking.RankingPeriod], dict[str, Any]]] = []

    def capture(lottery: str, periods: list[ranking.RankingPeriod], window: str) -> dict[str, Any]:
        summary = original(lottery, periods, window)
        captured.append((periods, summary.copy()))
        return summary

    monkeypatch.setattr(ranking, "summarize_periods", capture)
    rows = ranking.aggregate_ranking(
        "BIG_LOTTO", "RECENT_50", list(targets_by_id.values()), cells, {}
    )
    assert len(rows) == len(captured) == 2
    for row, (periods, summary) in zip(rows, captured, strict=True):
        expected = expected_by_strategy[row["strategy_id"]]
        assert (summary["successes"], summary["evaluated"], summary["missing"]) == (
            expected["successes"],
            expected["evaluated"],
            0,
        )
        for actual, reference in (
            ("rate", "actual_success_rate"),
            ("baseline", "iid_baseline"),
            ("exact_expectation", "mean_exact_expectation"),
        ):
            assert summary[actual] == Fraction(expected[reference])
            assert row[actual] == float(Fraction(expected[reference]))
        expected_delta = Fraction(expected["actual_success_rate"]) - Fraction(
            expected["iid_baseline"]
        )
        assert summary["delta"] == expected_delta
        assert row["delta"] == float(expected_delta)
        assert 100 * summary["structural_gain"] == Fraction(
            expected["structural_gain_percentage_points"]
        )
        assert 100 * summary["predictive_gain"] == Fraction(
            expected["predictive_gain_percentage_points"]
        )
        assert row["structural_gain"] == float(summary["structural_gain"])
        assert row["predictive_gain"] == float(summary["predictive_gain"])
        assert summary["delta"] == summary["structural_gain"] + summary["predictive_gain"]
        for period in periods:
            ref = expected_cell[(row["strategy_id"], period.target_draw_id)]
            assert period.exact_expectation == Fraction(ref["exact_expectation"])
            if (
                row["strategy_id"] == "research_conditional_transfer_entropy_k2"
                and ref["date"] == "2026-11-03"
            ):
                assert ref["stored_combination_success"] is True
                assert period.success is False


def test_geometry_cache_random_and_renumbering() -> None:
    rng = random.Random(20261209)
    draws = ranking.ranking_draws()
    for case in range(300):
        tickets: list[tuple[int, ...]] = []
        for _ in range(case % 6 + 1):
            if tickets and rng.random() < 0.2:
                tickets.append(rng.choice(tickets))
            else:
                tickets.append(tuple(sorted(rng.sample(range(1, 50), 6))))
        portfolio = tuple(tickets)
        exact = evaluate_portfolio(portfolio, draws=draws).official_ranked_prize
        assert ranking.exact_portfolio_probability(portfolio) == exact
        permutation = list(range(1, 50))
        rng.shuffle(permutation)
        renamed = tuple(tuple(permutation[n - 1] for n in ticket) for ticket in portfolio)
        assert ranking.portfolio_geometry_key(portfolio) == ranking.portfolio_geometry_key(renamed)
        assert ranking.exact_portfolio_probability(renamed) == exact


def test_exact_expectation_geometry_caches_539_and_power_renumberings() -> None:
    daily = ((1, 2, 3, 4, 5), (6, 7, 8, 9, 10))
    daily_cache_name = "_daily_539_geometry_probability"
    daily_cache = getattr(ranking, daily_cache_name)
    daily_cache.cache_clear()
    daily_exact = ranking.exact_daily_539_portfolio_probability(daily)
    daily_renamed = tuple(tuple(number + 20 for number in ticket) for ticket in daily)
    assert ranking.exact_daily_539_portfolio_probability(daily_renamed) == daily_exact
    assert daily_cache.cache_info().hits == 1

    power = (((1, 2, 3, 4, 5, 6), 1), ((7, 8, 9, 10, 11, 12), 2))
    power_cache_name = "_power_lotto_geometry_probability"
    power_cache = getattr(ranking, power_cache_name)
    power_cache.cache_clear()
    power_exact = ranking.exact_power_lotto_portfolio_probability(power)
    number_map = {number: number + 20 for number in range(1, 19)}
    power_renamed = tuple(
        (tuple(number_map[number] for number in main), {1: 8, 2: 6}[zone])
        for main, zone in power
    )
    assert ranking.exact_power_lotto_portfolio_probability(power_renamed) == power_exact
    assert power_cache.cache_info().hits == 1


def test_539_and_power_exact_gains_are_averaged_and_unknown_with_incomplete_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_summarize = ranking.summarize_periods
    captured: list[tuple[str, list[ranking.RankingPeriod], dict[str, Any]]] = []

    def capture(
        lottery: str, periods: list[ranking.RankingPeriod], window: str
    ) -> dict[str, Any]:
        summary = original_summarize(lottery, periods, window)
        captured.append((lottery, periods, summary.copy()))
        return summary

    monkeypatch.setattr(ranking, "summarize_periods", capture)

    def exercise(
        lottery: str,
        portfolios: tuple[tuple[tuple[tuple[int, ...], int | None], ...], ...],
    ) -> None:
        daily = lottery == "DAILY_539"
        winning_main = (1, 2, 3, 4, 5) if daily else (1, 2, 3, 4, 5, 6)
        winning_special = () if daily else (1,)
        targets = [
            {
                "run_id": "r",
                "target_draw_id": str(index),
                "target_draw_date": f"2026-01-0{index}",
                "main": json.dumps(winning_main),
                "special": json.dumps(winning_special),
            }
            for index in (1, 2)
        ]
        cells: list[dict[str, Any]] = []
        expectations: list[Fraction] = []
        for index, portfolio in enumerate(portfolios, start=1):
            saved = [
                (position, json.dumps(main), json.dumps([] if zone is None else [zone]))
                for position, (main, zone) in enumerate(portfolio, start=1)
            ]
            cells.append(
                {
                    "run_id": "r",
                    "target_draw_id": str(index),
                    "target_draw_date": f"2026-01-0{index}",
                    "strategy_id": "s",
                    "strategy_version": "v",
                    "execution_version": "e",
                    "dataset_identity": "d",
                    "execution_status": "COMPLETE",
                    "ticket_count": len(saved),
                    "ticket_evidence_valid": True,
                    "source_history_provenance_status": "VERIFIED",
                    "tickets": saved,
                }
            )
            if daily:
                expectations.append(
                    ranking.exact_daily_539_portfolio_probability(
                        tuple(main for main, _zone in portfolio)
                    )
                )
            else:
                expectations.append(
                    ranking.exact_power_lotto_portfolio_probability(
                        tuple((main, zone) for main, zone in portfolio if zone is not None)
                    )
                )

        row = ranking.aggregate_ranking(lottery, "FULL", targets, cells, {})[0]
        summary = captured[-1][2]
        exact = sum(expectations, Fraction()) / len(expectations)
        baseline = ranking.iid_period_probability(lottery, len(portfolios[0]))
        assert baseline is not None
        assert summary["exact_expectation"] == exact
        assert summary["structural_gain"] == exact - baseline
        assert summary["predictive_gain"] == 1 - exact
        assert row["exact_expectation"] == float(exact)
        assert row["structural_gain"] == float(exact - baseline)
        assert row["predictive_gain"] == float(1 - exact)
        period_expectations = [period.exact_expectation for period in captured[-1][1]]
        assert period_expectations == expectations

        incomplete_cells = [dict(cell) for cell in cells]
        incomplete_cells[1]["ticket_evidence_valid"] = False
        incomplete = ranking.aggregate_ranking(lottery, "FULL", targets, incomplete_cells, {})[0]
        assert incomplete["unknown"] == 1
        assert (
            incomplete["exact_expectation"],
            incomplete["structural_gain"],
            incomplete["predictive_gain"],
        ) == (None, None, None)

    daily_a = (((1, 2, 3, 4, 5), None), ((6, 7, 8, 9, 10), None))
    daily_b = (((1, 2, 3, 4, 5), None), ((1, 2, 6, 7, 8), None))
    power_a = (((1, 2, 3, 4, 5, 6), 1), ((7, 8, 9, 10, 11, 12), 2))
    power_b = (((1, 2, 3, 4, 5, 6), 1), ((7, 8, 9, 10, 11, 12), 1))
    exercise("DAILY_539", (daily_a, daily_b))
    exercise("POWER_LOTTO", (power_a, power_b))


def test_all_two_ticket_overlaps() -> None:
    draws = ranking.ranking_draws()
    first = tuple(range(1, 7))
    for overlap in range(6):
        second = tuple(range(1, overlap + 1)) + tuple(range(7, 13 - overlap))
        tickets = (first, second)
        assert (
            ranking.exact_portfolio_probability(tickets)
            == evaluate_portfolio(tickets, draws=draws).official_ranked_prize
        )


def test_missing_exact_and_other_lotteries() -> None:
    p = ranking.RankingPeriod("1", "2026-01-01", "EVALUATED", True, 1)
    for lottery in ("BIG_LOTTO", "DAILY_539"):
        row = ranking.summarize_periods(lottery, [p], "FULL")
        assert (row["exact_expectation"], row["structural_gain"], row["predictive_gain"]) == (
            None,
            None,
            None,
        )
        assert row["rate"] == 1
        assert row["baseline"] == ranking.iid_period_probability(lottery, 1)
        assert row["delta"] == 1 - row["baseline"]
    incomplete = ranking.summarize_periods(
        "BIG_LOTTO",
        [
            ranking.RankingPeriod(
                "1", "2026-01-01", "EVALUATED", True, 1, exact_expectation=Fraction(1, 2)
            ),
            ranking.RankingPeriod("2", "2026-01-02", "MISSING"),
        ],
        "FULL",
    )
    assert (
        incomplete["exact_expectation"],
        incomplete["structural_gain"],
        incomplete["predictive_gain"],
    ) == (None, None, None)
