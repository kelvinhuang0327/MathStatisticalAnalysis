from __future__ import annotations

# pyright: reportPrivateUsage=false
from datetime import date, timedelta

import pytest

from lottolab.application.strategy_descriptors import strategy_descriptors
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.strategies.adapters.base import InvalidOutput
from lottolab.strategies.adapters.biglotto_move_pair10 import (
    BigLottoMove10Swap360K5Adapter,
    BigLottoPair10OverlapSwitchK5Adapter,
    _choose_move10_layout,
    _choose_pair10_parent,
)

pytestmark = pytest.mark.synthetic

_PORTFOLIO = (
    (1, 2, 3, 4, 5, 6),
    (7, 8, 9, 10, 11, 12),
    (13, 14, 15, 16, 17, 18),
    (19, 20, 21, 22, 23, 24),
    (25, 26, 27, 28, 29, 30),
)


def _draw(index: int, main: tuple[int, ...] = (31, 32, 33, 34, 35, 36)) -> ReplayDraw:
    return ReplayDraw(
        LotteryType.BIG_LOTTO,
        str(103000001 + index),
        date(2020, 1, 1) + timedelta(days=index),
        main,
        37,
    )


def _history(count: int) -> tuple[ReplayDraw, ...]:
    return tuple(_draw(index) for index in range(count))


def _wins(tickets: tuple[tuple[int, ...], ...], draws: tuple[ReplayDraw, ...]) -> int:
    return sum(
        any(len(set(ticket) & set(draw.main_numbers)) >= 3 for ticket in tickets)
        or any(
            int(draw.draw_number) >= 103000081
            and len(set(ticket) & set(draw.main_numbers)) >= 2
            and draw.special_number in ticket
            for ticket in tickets
        )
        for draw in draws
    )


def test_move10_only_keeps_pool_and_accepts_strictly_better_swap() -> None:
    training = (*_history(750), _draw(750, (1, 2, 7, 31, 32, 33)))
    selected = _choose_move10_layout(_PORTFOLIO, training)

    assert selected != _PORTFOLIO
    assert {number for ticket in selected for number in ticket} == {
        number for ticket in _PORTFOLIO for number in ticket
    }
    assert _wins(selected, training) > _wins(_PORTFOLIO, training)


def test_move10_preserves_parent_when_no_strict_training_gain_exists() -> None:
    training = (*_history(750), _draw(750, (1, 2, 3, 4, 5, 6)))

    assert _choose_move10_layout(_PORTFOLIO, training) == _PORTFOLIO


def test_pair10_uses_same_stratum_discordant_wins_and_rank30_on_ties() -> None:
    assert _choose_pair10_parent(
        "GE19",
        (
            ("GE19", True, False),
            ("GE19", False, True),
            ("GE19", False, True),
            ("LT19", False, True),
        ),
    ) == "FIXED"
    assert _choose_pair10_parent(
        "GE19",
        (("GE19", True, False), ("GE19", False, True), ("LT19", False, True)),
    ) == "RANK30"
    assert _choose_pair10_parent("LT19", (("GE19", False, True),)) == "RANK30"


@pytest.mark.parametrize(
    "strategy",
    (BigLottoMove10Swap360K5Adapter(), BigLottoPair10OverlapSwitchK5Adapter()),
)
def test_move_pair10_reject_history_that_reaches_or_passes_target(
    strategy: BigLottoMove10Swap360K5Adapter | BigLottoPair10OverlapSwitchK5Adapter,
) -> None:
    history = _history(strategy.min_history)
    target = history[-1]

    with pytest.raises(InvalidOutput, match="strictly precede"):
        strategy.get_replay_tickets(history, target)


def test_move_pair10_descriptors_are_discoverable_once() -> None:
    ids = [item.strategy_id for item in strategy_descriptors()]

    assert ids.count(BigLottoMove10Swap360K5Adapter.strategy_id) == 1
    assert ids.count(BigLottoPair10OverlapSwitchK5Adapter.strategy_id) == 1
