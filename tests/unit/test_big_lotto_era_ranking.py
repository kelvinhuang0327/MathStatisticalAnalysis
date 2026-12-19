"""Synthetic historical targets and independent fair-draw reference values."""

import json
from fractions import Fraction
from math import comb

import pytest

from lottolab.application import replay_official_ranking as ranking
from lottolab.application.biglotto_layout_catalog import Tickets, layout_candidates
from lottolab.application.replay_official_ranking import JsonObject
from lottolab.application.win_rate_reliability import exact_binomial_interval

BEFORE = "103000080"
AFTER = "103000081"
TOTAL = comb(49, 6)
OLD = Fraction(sum(comb(6, h) * comb(43, 6 - h) for h in range(3, 7)), TOTAL)
CURRENT = OLD + Fraction(comb(6, 2) * comb(42, 3), TOTAL)
IID_OLD, IID_CURRENT = (1 - (1 - p) ** 10 for p in (OLD, CURRENT))
SEALED = next(item.tickets for item in layout_candidates(10) if item.source == "sealed_geometry")
EXACT_OLD = Fraction(364025, 1997688)
EXACT_CURRENT = Fraction(536005, 1827672)
SEVENTH = (1, 2, 4, 8, 13, 21)
GENERAL = (1, 2, 3, 8, 13, 21)
MISS = (15, 16, 17, 18, 19, 20)


@pytest.fixture(autouse=True)
def isolate_era_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ranking.EXACT_EXPECTATION_CACHE_DB_ENV, raising=False)
    ranking.configure_exact_expectation_cache(None)


def _evidence(issue: object, tickets: Tickets) -> tuple[JsonObject, JsonObject]:
    # Only the first ticket in SEALED can win, and only through the special.
    common = {"run_id": "run", "target_draw_date": "2014-01-01", "target_draw_id": issue}
    target = {**common, "main": "[1,2,3,5,9,14]", "special": "[4]"}
    cell = {
        **common,
        "strategy_id": "synthetic",
        "strategy_version": "v1",
        "execution_version": "e",
        "dataset_identity": "d",
        "execution_status": "COMPLETE",
        "source_history_provenance_status": "VERIFIED",
        "ticket_evidence_valid": True,
        "ticket_count": len(tickets),
        "tickets": [(i, json.dumps(ticket), "[]") for i, ticket in enumerate(tickets, 1)],
    }
    return target, cell


def _rank(evidence: list[tuple[JsonObject, JsonObject]], window: str = "FULL") -> JsonObject:
    targets, cells = zip(*evidence, strict=True)
    rows = ranking.aggregate_ranking("BIG_LOTTO", window, list(targets), list(cells), {})
    assert len(rows) == 1
    return rows[0]


@pytest.mark.parametrize(
    ("tickets", "old_win"),
    [
        ((SEVENTH,), False),
        ((GENERAL,), True),
        ((MISS, SEVENTH), False),
        ((SEVENTH, GENERAL), True),
        ((SEVENTH, SEVENTH), False),
    ],
)
def test_historical_boundary_and_paid_positions(tickets: Tickets, old_win: bool) -> None:
    for issue, won, single in ((BEFORE, old_win, OLD), (AFTER, True, CURRENT)):
        row = _rank([_evidence(issue, tickets)])
        assert (row["successes"], row["evaluated"], row["missing"]) == (int(won), 1, 0)
        assert row["ticket_count"] == len(tickets)
        assert row["baseline"] == float(1 - (1 - single) ** len(tickets))
        if len(set(tickets)) == 1:
            assert row["exact_expectation"] == float(single)


def test_two_period_reliability_uses_each_geometry_and_era() -> None:
    row = _rank([_evidence(BEFORE, SEALED), _evidence(AFTER, (SEVENTH,) * 10)])
    expected = (EXACT_OLD + CURRENT) / 2
    variance = EXACT_OLD * (1 - EXACT_OLD) + CURRENT * (1 - CURRENT)
    low, high = exact_binomial_interval(1, 2)
    assert row["exact_expectation"] == float(expected)
    tail = float(1 - (1 - EXACT_OLD) * (1 - CURRENT))
    assert row["predictive_gain_p_value"] == pytest.approx(tail)
    assert row["minimum_detectable_gain"] == pytest.approx(
        ranking.minimum_detectable_gain(float(variance), 2)
    )
    assert row["predictive_gain_ci_low"] == pytest.approx(low - float(expected))
    assert row["predictive_gain_ci_high"] == pytest.approx(high - float(expected))


@pytest.mark.parametrize(
    ("window", "old", "current", "warmup", "evaluated_old"),
    [
        ("FULL", 814, 1279, 0, 814),
        ("FULL", 4, 2, 3, 1),
        ("RECENT_750", 10, 750, 0, 0),
        ("RECENT_750", 101, 650, 0, 100),
        ("RECENT_300", 41, 260, 0, 40),
        ("RECENT_50", 11, 40, 0, 10),
    ],
)
def test_weighted_ranking(
    window: str, old: int, current: int, warmup: int, evaluated_old: int
) -> None:
    evidence = [_evidence(str(int(AFTER) + offset), SEALED) for offset in range(-old, current)]
    for _, cell in evidence[:warmup]:
        cell.update(execution_status="NOT_ELIGIBLE", tickets=[], ticket_count=None)
    row = _rank(evidence, window)
    n = evaluated_old + current
    baseline = (evaluated_old * IID_OLD + current * IID_CURRENT) / n
    exact = (evaluated_old * EXACT_OLD + current * EXACT_CURRENT) / n
    rate = Fraction(current, n)
    assert (row["successes"], row["evaluated"], row["missing"]) == (current, n, 0)
    assert row["warmup_excluded_count"] == warmup
    assert row["rank"] == 1
    assert row["rate"] == float(rate)
    assert row["baseline"] == float(baseline)
    assert row["exact_expectation"] == float(exact)
    assert row["delta"] == float(rate - baseline)
    assert row["structural_gain"] == float(exact - baseline)
    assert row["predictive_gain"] == float(rate - exact)
    assert row["delta"] == pytest.approx(row["structural_gain"] + row["predictive_gain"])


@pytest.mark.parametrize("issue", [None, True, 0, -1, "", "0", "\uff11", " 103000081", "bad"])
def test_invalid_issue_withholds_history(issue: object) -> None:
    target, cell = _evidence(issue, (SEVENTH,))
    if issue is None:
        del target["target_draw_id"], cell["target_draw_id"]
    row = _rank([(target, cell)])
    assert (row["unknown"], row["evaluated"], row["successes"]) == (1, 0, 0)
    assert row["rate"] is row["rank"] is row["baseline"] is row["exact_expectation"] is None
    assert row["structural_gain"] is row["predictive_gain"] is None


def test_missing_target_suppresses_mixed_metrics() -> None:
    first, cell = _evidence(BEFORE, (SEVENTH,))
    last, _ = _evidence(AFTER, (SEVENTH,))
    (row,) = ranking.aggregate_ranking("BIG_LOTTO", "FULL", [first, last], [cell], {})
    assert (row["evaluated"], row["successes"], row["missing"]) == (1, 0, 1)
    assert row["rank"] is row["rate"] is row["baseline"] is row["exact_expectation"] is None
    assert row["delta"] is row["structural_gain"] is row["predictive_gain"] is None
    assert all(row[key] is None for key in ranking.RELIABILITY_FIELDS)


def test_independent_era_reference_values() -> None:
    assert Fraction(4654, 249711) == OLD
    assert Fraction(7729, 249711) == CURRENT
    assert ranking.single_ticket_probability("BIG_LOTTO", rule_o=True) == OLD
    assert ranking.single_ticket_probability("BIG_LOTTO") == CURRENT
    assert ranking.iid_period_probability("BIG_LOTTO", 10, rule_o=True) == IID_OLD
    assert ranking.iid_period_probability("BIG_LOTTO", 10) == IID_CURRENT
    assert ranking.exact_portfolio_probability(SEALED, rule_o=True) == EXACT_OLD
    assert ranking.exact_portfolio_probability(SEALED) == EXACT_CURRENT
    iid = (814 * IID_OLD + 1279 * IID_CURRENT) / 2093
    exact = (814 * EXACT_OLD + 1279 * EXACT_CURRENT) / 2093
    assert exact == Fraction(44962471615, 179789922312)
    assert iid != 1 - (1 - (814 * OLD + 1279 * CURRENT) / 2093) ** 10
    assert f"{100 * iid:.12f}" == "23.155583966562"
    assert f"{100 * (exact - iid):.12f}" == "1.852754118691"
    assert f"{100 * (IID_CURRENT - iid):.12f}" == "3.822389684075"
    assert f"{100 * (EXACT_CURRENT - exact):.12f}" == "4.318860668133"
    assert f"{100 * (EXACT_CURRENT - IID_CURRENT - exact + iid):.12f}" == "0.496470984059"
