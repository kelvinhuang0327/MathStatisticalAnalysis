from __future__ import annotations

from datetime import date, timedelta

from lottolab.application.biglotto_front12_k5 import (
    FrontTwoPartitionK5,
    choose_front_two_partition,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw, ReplayTicket

FIXED = (
    (13, 14, 15, 16, 17, 18),
    (19, 20, 21, 22, 23, 24),
    (25, 26, 27, 28, 29, 30),
)


def _history(
    *,
    start_issue: int = 1,
    main: tuple[int, ...] = (31, 32, 33, 34, 35, 36),
    special: int = 37,
) -> tuple[ReplayDraw, ...]:
    origin = date(2000, 1, 1)
    return tuple(
        ReplayDraw(
            lottery_type=LotteryType.BIG_LOTTO,
            draw_number=str(start_issue + index),
            draw_date=origin + timedelta(days=index),
            main_numbers=main,
            special_number=special,
        )
        for index in range(751)
    )


def _parent(
    first: tuple[int, ...] = (1, 4, 5, 6, 7, 8),
    second: tuple[int, ...] = (2, 3, 9, 10, 11, 12),
) -> tuple[ReplayTicket, ...]:
    return tuple(
        ReplayTicket(ticket_position=index, main_numbers=numbers)
        for index, numbers in enumerate((first, second, *FIXED), start=1)
    )


def _target(history: tuple[ReplayDraw, ...]) -> ReplayDraw:
    last = history[-1]
    return ReplayDraw(
        lottery_type=LotteryType.BIG_LOTTO,
        draw_number=str(int(last.draw_number) + 1),
        draw_date=last.draw_date + timedelta(days=1),
        main_numbers=(40, 41, 42, 43, 44, 45),
        special_number=46,
    )


def test_partition_exhausts_462_and_keeps_parent_on_tied_zero_score() -> None:
    history = _history()

    result = choose_front_two_partition(history, _target(history), _parent())

    assert result.candidate_count == 462
    assert result.covered_training_periods == 0
    assert result.parent_covered_training_periods == 0
    assert result.selected_parent is True
    assert result.tickets == ((1, 4, 5, 6, 7, 8), (2, 3, 9, 10, 11, 12))


def test_partition_improves_parent_using_prior_draws_only() -> None:
    history = _history(main=(1, 2, 3, 31, 32, 33), special=34)
    target = _target(history)

    result = choose_front_two_partition(history, target, _parent())

    assert result.candidate_count == 462
    assert result.parent_covered_training_periods == 0
    assert result.covered_training_periods == 751
    assert result.selected_parent is False
    assert {1, 2, 3}.issubset(result.tickets[0])
    assert target.main_numbers == (40, 41, 42, 43, 44, 45)


def test_seventh_prize_rule_uses_each_history_draw_boundary() -> None:
    history = _history(
        start_issue=103000081,
        main=(1, 2, 31, 32, 33, 34),
        special=3,
    )

    result = choose_front_two_partition(history, _target(history), _parent())

    assert result.covered_training_periods == 751


def test_class_uses_existing_weighted_pool10_layout_parent() -> None:
    strategy = FrontTwoPartitionK5()

    assert strategy.strategy_id == "research_cwmc_weighted_pool10_front12_partition_k5_r4"
    assert strategy.native_ticket_count == 5
    assert strategy.min_history == 751


def test_class_uses_only_the_latest_751_draws_when_more_history_is_passed() -> None:
    base_history = _history(start_issue=11)
    earlier_history = tuple(
        ReplayDraw(
            lottery_type=LotteryType.BIG_LOTTO,
            draw_number=str(issue),
            draw_date=date(1999, 12, 21) + timedelta(days=issue),
            main_numbers=(31, 32, 33, 34, 35, 36),
            special_number=37,
        )
        for issue in range(1, 11)
    )
    extended_history = (*earlier_history, *base_history)
    target = _target(base_history)
    strategy = FrontTwoPartitionK5()

    assert strategy.get_replay_tickets(base_history, target) == strategy.get_replay_tickets(
        extended_history, target
    )


def test_class_rejects_target_or_future_draw_in_supplied_history() -> None:
    history = _history()
    target = _target(history)

    try:
        FrontTwoPartitionK5().get_replay_tickets((*history, target), target)
    except ValueError as exc:
        assert "strictly earlier" in str(exc)
    else:
        raise AssertionError("a target draw in history should be rejected")


def test_rejects_missing_special_or_non_prior_history() -> None:
    history = _history()
    missing_special = list(history)
    last = missing_special[-1]
    missing_special[-1] = ReplayDraw(
        lottery_type=LotteryType.BIG_LOTTO,
        draw_number=last.draw_number,
        draw_date=last.draw_date,
        main_numbers=last.main_numbers,
        special_number=None,
    )

    try:
        choose_front_two_partition(tuple(missing_special), _target(history), _parent())
    except ValueError as exc:
        assert "special numbers" in str(exc)
    else:
        raise AssertionError("missing historical special number should be rejected")

    try:
        choose_front_two_partition(history, history[-1], _parent())
    except ValueError as exc:
        assert "earlier" in str(exc)
    else:
        raise AssertionError("history reaching the target should be rejected")
