"""Forward log and next-draw entry for 539 and Power Lotto (D1)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from tools.msa_forward_next import (
    InputError,
    next_scheduled_date,
    record_command,
    target_for_next_draw,
)
from tools.msa_forward_structural_log import Portfolio, run_record, run_score

from lottolab.application.other_lottery_forward_variants import (
    join_power_ticket,
    power_forward_variant,
    power_portfolio_wins,
    random_power_probability,
    split_power_ticket,
    t539_forward_variant,
    t539_wins,
)
from lottolab.application.power_lotto_exact import exact_power_success
from lottolab.application.structural_forward_log import (
    GENESIS_HASH,
    DrawOutcome,
    build_records,
    score_log,
)
from lottolab.application.t539_best_layout import exact_t539_success_probability
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw

TAIPEI = ZoneInfo("Asia/Taipei")
EARLY = datetime(2026, 12, 14, 1, 0, tzinfo=UTC)  # 09:00 Taipei, Monday
POWER_FIVE = (
    ((1, 2, 3, 4, 5, 6), 1),
    ((1, 2, 3, 4, 5, 7), 1),
    ((1, 2, 3, 4, 5, 8), 2),
    ((1, 2, 3, 4, 9, 10), 2),
    ((11, 12, 13, 14, 15, 16), 3),
)
T539_THREE = ((1, 2, 3, 4, 5), (1, 2, 3, 4, 6), (1, 2, 3, 7, 8))


def test_power_variant_keeps_preferences_and_is_never_worse() -> None:
    variant = power_forward_variant("p", POWER_FIVE)
    assert variant.ticket_count == 5
    assert all(len(ticket) == 7 for ticket in (*variant.tickets, *variant.original_tickets))
    structural = [split_power_ticket(t) for t in variant.tickets]
    original = [split_power_ticket(t) for t in variant.original_tickets]
    assert variant.structural_probability == exact_power_success(structural)
    assert variant.original_probability == exact_power_success(original)
    assert variant.structural_probability > variant.original_probability
    assert variant.random_probability == random_power_probability(5)
    assert split_power_ticket(join_power_ticket(((6, 5, 4, 3, 2, 1), 8))) == (
        (1, 2, 3, 4, 5, 6),
        8,
    )

    single = power_forward_variant("one", (((7, 8, 9, 10, 11, 12), 4),))
    assert single.tickets == single.original_tickets
    with pytest.raises(ValueError, match="no known Power Lotto layout"):
        power_forward_variant("thirteen", [((1, 2, 3, 4, 5, 6), 1)] * 13)


def test_539_variant_uses_the_best_known_layout() -> None:
    variant = t539_forward_variant("t", T539_THREE)
    assert variant.structural_probability == exact_t539_success_probability(variant.tickets)
    assert variant.structural_probability > variant.original_probability


def test_win_rules_match_the_exact_definitions() -> None:
    winning = (1, 2, 3, 4, 5, 6)
    assert power_portfolio_wins([(1, 2, 3, 30, 31, 32, 8)], winning, 1)
    assert power_portfolio_wins([(1, 20, 21, 30, 31, 32, 5)], winning, 5)
    assert not power_portfolio_wins([(1, 20, 21, 30, 31, 32, 4)], winning, 5)
    assert not power_portfolio_wins([(20, 21, 22, 30, 31, 32, 5)], winning, 5)
    assert t539_wins([(1, 2, 30, 31, 32)], (1, 2, 3, 4, 5))
    assert not t539_wins([(1, 20, 30, 31, 32)], (1, 2, 3, 4, 5))


def test_score_reads_only_the_requested_lottery() -> None:
    power = build_records(
        [(power_forward_variant("p", POWER_FIVE), "v1")],
        target_draw_id="115000050",
        target_draw_date="2026-12-14",
        history_last_draw_id="115000049",
        source_commit="abc",
        recorded_at=EARLY,
        previous_hash=GENESIS_HASH,
        lottery_type="POWER_LOTTO",
    )
    t539 = build_records(
        [(t539_forward_variant("t", T539_THREE), "v1")],
        target_draw_id="115000050",
        target_draw_date="2026-12-14",
        history_last_draw_id="115000049",
        source_commit="abc",
        recorded_at=EARLY,
        previous_hash=power[-1].record_hash,
        lottery_type="DAILY_539",
    )
    assert power[0].lottery_type == "POWER_LOTTO"
    assert t539[0].lottery_type == "DAILY_539"
    records = (*power, *t539)
    power_outcome = {"115000050": DrawOutcome("115000050", (1, 2, 3, 4, 5, 6), 1)}
    scores, late = score_log(records, power_outcome, "POWER_LOTTO")
    assert late == 0
    assert [(s.strategy_id, s.structural_successes) for s in scores] == [("p", 1)]
    t539_outcome = {"115000050": DrawOutcome("115000050", (30, 31, 32, 33, 34), None)}
    scores, _ = score_log(records, t539_outcome, "DAILY_539")
    assert [(s.strategy_id, s.structural_successes) for s in scores] == [("t", 0)]


def _power_draws(count: int) -> list[ReplayDraw]:
    start = date(2026, 11, 2)  # a Monday
    return [
        ReplayDraw(
            LotteryType.POWER_LOTTO,
            f"1150000{index + 1:02d}",
            start + timedelta(days=7 * index),
            (1, 2, 3, 4, 5, 6),
            1,
        )
        for index in range(count)
    ]


def _power_generator(
    history: tuple[ReplayDraw, ...], target: ReplayDraw
) -> tuple[dict[str, Portfolio], dict[str, str]]:
    assert target.lottery_type is LotteryType.POWER_LOTTO
    assert target.main_numbers == (0,)
    rows = tuple(join_power_ticket(ticket) for ticket in POWER_FIVE)
    return {"p": (rows, "v1")}, {}


def test_power_record_then_score_end_to_end(tmp_path: Path) -> None:
    log = tmp_path / "_scratch" / "power.jsonl"
    draws = _power_draws(6)
    text, code = run_record(
        draws=draws,
        generator=_power_generator,
        log=log,
        target_draw_id="115000007",
        target_draw_date="2026-12-14",
        strategy_ids=None,
        write=True,
        now=EARLY,
        commit="abc",
        lottery=LotteryType.POWER_LOTTO,
    )
    assert code == 0 and "已寫入 1 行" in text
    line = json.loads(log.read_text().splitlines()[0])
    assert line["lottery_type"] == "POWER_LOTTO"
    assert all(len(ticket) == 7 for ticket in line["structural_tickets"])
    drawn = [
        *draws,
        ReplayDraw(LotteryType.POWER_LOTTO, "115000007", date(2026, 12, 14), (1, 2, 3, 4, 5, 6), 2),
    ]
    payload = json.loads(
        run_score(draws=drawn, log=log, as_json=True, lottery=LotteryType.POWER_LOTTO)[0]
    )
    assert payload["strategies"][0]["structural_successes"] == 1


def test_schedules_follow_each_lottery() -> None:
    saturday = date(2026, 12, 12)
    assert next_scheduled_date(saturday, (), LotteryType.DAILY_539) == date(2026, 12, 14)
    assert next_scheduled_date(date(2026, 12, 14), (), LotteryType.DAILY_539) == date(
        2026, 12, 15
    )
    assert next_scheduled_date(date(2026, 12, 14), (), LotteryType.POWER_LOTTO) == date(
        2026, 12, 17
    )
    assert next_scheduled_date(date(2026, 12, 17), (), LotteryType.POWER_LOTTO) == date(
        2026, 12, 21
    )
    assert next_scheduled_date(saturday, [date(2026, 12, 14)], LotteryType.DAILY_539) == date(
        2026, 12, 15
    )


def test_next_target_for_539_and_mixed_draws() -> None:
    latest = ReplayDraw(LotteryType.DAILY_539, "115000300", date(2026, 12, 12), (1, 2, 3, 4, 5))
    target = target_for_next_draw(
        (latest,),
        closed_dates=(),
        now=datetime(2026, 12, 13, 12, tzinfo=TAIPEI),
        lottery=LotteryType.DAILY_539,
    )
    assert target == ("115000301", date(2026, 12, 14))
    with pytest.raises(InputError, match="not all Power Lotto"):
        target_for_next_draw(
            (latest,),
            closed_dates=(),
            now=datetime(2026, 12, 13, 12, tzinfo=TAIPEI),
            lottery=LotteryType.POWER_LOTTO,
        )
    command = record_command(
        Path("copy.db"), Path("log.jsonl"), "115000301", date(2026, 12, 14), LotteryType.DAILY_539
    )
    assert command[command.index("--lottery") + 1] == "DAILY_539"
    assert command[-1] == "--write"
