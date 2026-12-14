"""Dated weekly purchase list built on the #707 optimizer and the proven catalog."""

# ruff: noqa: RUF001 (Traditional Chinese punctuation)

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

import pytest
from tools import msa_weekly_purchase_plan as cli

from lottolab.application.biglotto_layout_catalog import OFFICIAL_ANY_PRIZE, exact_win_probability
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.application.weekly_budget import BIG, DAILY, GAMES, POWER, Game, layout, optimize
from lottolab.application.weekly_purchase_plan import (
    POWER_K9_UPPER_BOUND,
    STRATEGY_ID,
    DrawPurchase,
    build_week_plan,
    forward_records,
    layout_status,
    proven_optimum,
    strategy_version_hash,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw

TAIPEI = ZoneInfo("Asia/Taipei")
MONDAY = date(2026, 12, 21)
RESULTS = Path(__file__).resolve().parents[2] / "docs/research/matrix-native-results"
ACCEPTANCE = {
    100: Fraction(2034, 9139),
    300: Fraction(115742, 191919),
    500: Fraction(156697, 191919),
    1000: Fraction(1925295865, 1961515521),
}


def _exact(draw: DrawPurchase) -> Fraction:
    if draw.game == DAILY:
        return exact_t539_success_probability([t.main_numbers for t in draw.tickets])
    if draw.game == POWER:
        return exact_power_success(
            (t.main_numbers, cast(int, t.special_number)) for t in draw.tickets
        )
    return exact_win_probability([t.main_numbers for t in draw.tickets], OFFICIAL_ANY_PRIZE)


@pytest.mark.parametrize(("budget", "theory"), ACCEPTANCE.items())
def test_acceptance_budgets_list_the_whole_week_and_match_the_optimizer(
    budget: int, theory: Fraction
) -> None:
    week = build_week_plan(budget, MONDAY + timedelta(days=3))
    assert week.week_start == MONDAY
    assert len(week.draws) == sum(len(g.weekdays) for g in GAMES) == 10
    assert [d.draw_date for d in week.draws] == sorted(d.draw_date for d in week.draws)
    assert all(MONDAY <= d.draw_date < MONDAY + timedelta(days=7) for d in week.draws)
    assert all(d.draw_date.weekday() in d.game.weekdays for d in week.draws)
    assert week.plan == optimize(budget)
    assert week.week_probability == week.plan.probability == theory
    assert sum(d.cost for d in week.draws) == week.plan.spent == budget
    assert sum((d.expected_prize for d in week.draws), Fraction()) == week.plan.expected_prize
    assert week.purchases
    for draw in week.purchases:
        assert _exact(draw) == draw.probability
        optimum = proven_optimum(draw.game, len(draw.tickets))
        if draw.status == "PROVEN_OPTIMUM":
            assert draw.probability == optimum
        else:
            # 539 K11-K20 and Power Lotto K9 are best known, not proven.
            assert draw.status == "BEST_KNOWN" and optimum is None


def test_every_ticket_is_a_catalog_ticket_for_every_budget() -> None:
    for budget in range(0, 5801, 50):
        week = build_week_plan(budget, MONDAY)
        assert week.week_probability == week.plan.probability
        for draw in week.draws:
            k = len(draw.tickets)
            if not k:
                assert draw.probability == 0 and draw.status is None
                continue
            catalog = layout(draw.game, k)
            rows = tuple(
                (*t.main_numbers, t.special_number) if t.special_number else t.main_numbers
                for t in draw.tickets
            )
            assert rows == catalog.tickets
            assert draw.probability == catalog.probability
            proven = draw.status == "PROVEN_OPTIMUM"
            assert proven == (proven_optimum(draw.game, k) is not None)
            assert proven == ((draw.game, k) != (POWER, 9) and not (draw.game == DAILY and k > 10))


@pytest.mark.parametrize("game", GAMES)
def test_catalog_layouts_reach_the_certified_optimum(game: Game) -> None:
    for k in range(1, game.max_k + 1):
        optimum = proven_optimum(game, k)
        if (game, k) == (POWER, 9):
            assert optimum is None and layout_status(game, k) == "BEST_KNOWN"
            assert layout(game, k).probability < POWER_K9_UPPER_BOUND
            continue
        if game == DAILY and k > 10:
            assert optimum is None and layout_status(game, k) == "BEST_KNOWN"
            continue
        assert optimum == layout(game, k).probability
        assert layout_status(game, k) == "PROVEN_OPTIMUM"


def test_pinned_optima_match_the_research_certificates() -> None:
    t539 = json.loads((RESULTS / "t539-k8-k10-exhaustive-optimum-r1.json").read_text())
    for k in (8, 9, 10):
        count = t539["payload"]["counts"][str(k)]
        assert count["catalog"]["is_optimal"] is True
        assert proven_optimum(DAILY, k) == Fraction(count["optimum_probability"])
    power = json.loads((RESULTS / "p638-k7-k9-optimality-r1.json").read_text())
    for k in (7, 8):
        assert power[f"k{k}"]["catalog_is_optimal"] is True
        assert proven_optimum(POWER, k) == Fraction(power[f"k{k}"]["optimum_probability"])
    bound = json.loads((RESULTS / "p638-k9-tree-bound-r1.json").read_text())
    assert Fraction(bound["bound"]["probability"]) == POWER_K9_UPPER_BOUND
    assert Fraction(bound["catalog"]["probability"]) == layout(POWER, 9).probability
    assert proven_optimum(BIG, 10) == layout(BIG, 10).probability


def _canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _key(record: dict[str, object]) -> dict[str, object]:
    return cast(dict[str, object], record["key"])


def _number(record: dict[str, object]) -> str:
    return cast(str, _key(record)["target_draw_number"])


def _history(last_monday: date) -> dict[LotteryType, tuple[ReplayDraw, ...]]:
    """One synthetic draw per lottery, on its last draw day before ``last_monday``."""
    last = {
        LotteryType.BIG_LOTTO: (last_monday - timedelta(days=3), "115000120", None),
        LotteryType.DAILY_539: (last_monday - timedelta(days=2), "115000300", None),
        LotteryType.POWER_LOTTO: (last_monday - timedelta(days=4), "115000100", 3),
    }
    return {
        lottery: (ReplayDraw(lottery, number, day, (1, 2, 3, 4, 5, 6), zone),)
        for lottery, (day, number, zone) in last.items()
    }


def _loader(history: dict[LotteryType, tuple[ReplayDraw, ...]]) -> cli.DrawLoader:
    return lambda _db, lottery: history[lottery]


def _record_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    week: date,
    now: datetime,
    budgets: tuple[int, ...],
    history: dict[LotteryType, tuple[ReplayDraw, ...]],
) -> tuple[int, list[dict[str, object]], str]:
    database = tmp_path / "copy.db"
    database.write_bytes(b"")
    code = cli.main(
        [
            "--format",
            "record",
            "--db",
            str(database),
            "--week",
            week.isoformat(),
            "--budget",
            *map(str, budgets),
        ],
        now=now,
        draw_loader=_loader(history),
        commit_reader=lambda: "0" * 40,
    )
    out = capsys.readouterr()
    return code, [json.loads(line) for line in out.out.splitlines()], out.err


def test_forward_records_use_the_scoreboard_settlement_fields(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime(2026, 12, 20, 12, tzinfo=TAIPEI)
    code, records, err = _record_run(
        tmp_path, capsys, week=MONDAY, now=now, budgets=(1000, 5000), history=_history(MONDAY)
    )
    assert code == 0, err
    plans = {b: build_week_plan(b, MONDAY) for b in (1000, 5000)}
    assert len(records) == sum(len(p.purchases) for p in plans.values())
    seen: set[tuple[object, str, int]] = set()
    for record in records:
        unsigned = {k: v for k, v in record.items() if k != "settlement_sha256"}
        digest = hashlib.sha256(_canonical(unsigned).encode()).hexdigest()
        assert record["settlement_sha256"] == digest
        assert record["status"] == "OUTCOME_UNAVAILABLE"
        assert record["recorded_at"] == now.astimezone(UTC).isoformat()
        key = cast(dict[str, object], record["key"])
        assert set(key) == {"lottery_type", "target_draw_number", "forecast_stream_id", "version"}
        number = cast(str, key["target_draw_number"])
        assert number.isdecimal() and key["version"] == 1
        tickets = cast(list[dict[str, object]], record["archived_tickets"])
        assert tickets and record["ticket_count"] == len(tickets)
        parameters = cast(dict[str, object], tickets[0]["strategy_parameters"])
        budget = cast(int, parameters["budget_twd"])
        fallback = _canonical(
            {"strategy_version": tickets[0]["strategy_version"], "parameters": parameters}
        )
        assert hashlib.sha256(fallback.encode()).hexdigest() == strategy_version_hash(budget)
        assert all(t["strategy_version_hash"] == strategy_version_hash(budget) for t in tickets)
        assert all(t["strategy_id"] == STRATEGY_ID for t in tickets)
        draw = next(
            d
            for d in plans[budget].purchases
            if d.draw_date.isoformat() == record["target_draw_date"]
            and d.game.lottery.value == key["lottery_type"]
        )
        assert [t["main_numbers"] for t in tickets] == [list(x.main_numbers) for x in draw.tickets]
        assert [t.get("special_number") for t in tickets] == [
            x.special_number for x in draw.tickets
        ]
        probability = cast(dict[str, str], record["exact_portfolio_probability"])
        exact = Fraction(int(probability["numerator"]), int(probability["denominator"]))
        assert exact == draw.probability
        assert (key["lottery_type"], number, budget) not in seen
        seen.add((key["lottery_type"], number, budget))
    numbers = {(_key(r)["lottery_type"], r["target_draw_date"]): _number(r) for r in records}
    assert numbers[("DAILY_539", "2026-12-21")] == "115000301"
    assert numbers[("DAILY_539", "2026-12-26")] == "115000306"


def test_forward_records_reset_the_sequence_at_the_roc_year(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monday = date(2026, 12, 28)
    now = datetime(2026, 12, 27, 9, tzinfo=TAIPEI)
    code, records, err = _record_run(
        tmp_path, capsys, week=monday, now=now, budgets=(5000,), history=_history(monday)
    )
    assert code == 0, err
    by_date = {r["target_draw_date"]: _number(r) for r in records}
    assert by_date["2026-12-31"] == "115000304"
    assert by_date["2027-01-01"] == "116000001"
    assert by_date["2027-01-02"] == "116000002"


def test_forward_records_refuse_late_or_stale_inputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    late = datetime(2026, 12, 21, 20, tzinfo=TAIPEI)
    code, records, err = _record_run(
        tmp_path, capsys, week=MONDAY, now=late, budgets=(100,), history=_history(MONDAY)
    )
    assert (code, records) == (2, []) and "past 20:00" in err
    early = datetime(2026, 12, 20, 9, tzinfo=TAIPEI)
    stale = _history(MONDAY - timedelta(days=7))
    code, records, err = _record_run(
        tmp_path, capsys, week=MONDAY, now=early, budgets=(100,), history=stale
    )
    assert (code, records) == (2, []) and "update the copy" in err
    assert cli.main(["--format", "record"], now=early) == 2
    assert "needs --db" in capsys.readouterr().err
    with pytest.raises(KeyError):
        forward_records(build_week_plan(100, MONDAY), {}, recorded_at="x", source_commit=None)


def test_text_and_json_show_both_week_probabilities(capsys: pytest.CaptureFixture[str]) -> None:
    now = datetime(2026, 12, 16, 9, tzinfo=TAIPEI)
    assert cli.main(["--budget", "1000"], now=now) == 0
    text = capsys.readouterr().out
    assert "2026-12-21 至 2026-12-27" in text
    assert "逐期合成 1925295865/1961515521" in text
    assert "#707 理論值 98.1535%（1925295865/1961515521）　相等" in text
    assert "01 02 03 04 05" in text and "已證明最佳" in text and "已知最佳（未證明）" in text
    assert cli.main(["--budget", "100", "300", "500", "1000", "--format", "json"], now=now) == 0
    document = json.loads(capsys.readouterr().out)
    for result, (budget, theory) in zip(document["results"], ACCEPTANCE.items(), strict=True):
        assert result["budget_twd"] == budget
        assert result["week_probability_exact"] == result["optimizer_probability_exact"]
        assert Fraction(result["week_probability_exact"]) == theory
        assert result["week_equals_optimizer"] is True
        assert len(result["draws"]) == 10
        first = result["draws"][0]
        assert list(first)[-1] == "estimated_gross_prize_twd"
