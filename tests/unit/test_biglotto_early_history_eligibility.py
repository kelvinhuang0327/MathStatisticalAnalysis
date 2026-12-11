"""Regression checks using the real causal histories preceding early failures."""

# pyright: reportPrivateUsage=false
from datetime import date

import pytest

from lottolab.application.historical_replay_adapters import BigLottoReplayAdapter
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.use_cases.historical_replay_controller import HistoricalReplayController
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayCellStatus, ReplayDraw

_IDS = (
    ("legacy_biglotto__predict_biglotto_6bets_cluster__1fd9e8a7ae2a", 3),
    ("legacy_biglotto__predict_biglotto_7bets_cluster__8f55b5d94669", 3),
    ("legacy_biglotto__predict_biglotto_7bets_cluster__8f55b5d94669__disjoint_repair_v1", 3),
    ("legacy_biglotto__predict_biglotto_apriori__cda690ae84c2", 9),
    ("legacy_biglotto__predict_biglotto_apriori__cda690ae84c2__disjoint_repair_v1", 9),
)
_ROWS = (
    ("2007-01-02", (13, 21, 23, 27, 31, 49), 19),
    ("2007-01-05", (12, 19, 23, 42, 44, 48), 33),
    ("2007-01-09", (26, 28, 35, 39, 44, 45), 18),
    ("2007-01-12", (10, 16, 26, 28, 31, 33), 44),
    ("2007-01-16", (13, 28, 33, 38, 43, 48), 4),
    ("2007-01-19", (6, 26, 27, 44, 45, 46), 2),
    ("2007-01-23", (6, 7, 15, 31, 36, 44), 29),
    ("2007-01-26", (8, 13, 18, 26, 34, 36), 17),
    ("2007-01-30", (6, 18, 26, 39, 42, 45), 14),
)
_DRAWS = tuple(
    ReplayDraw(
        LotteryType.BIG_LOTTO, str(96000001 + index), date.fromisoformat(day), numbers, special
    )
    for index, (day, numbers, special) in enumerate(_ROWS)
)


@pytest.mark.parametrize(("strategy_id", "minimum"), _IDS)
def test_early_failures_are_ineligible_and_first_eligible_history_runs(
    strategy_id: str, minimum: int
) -> None:
    bindings, _ = native_strategy_inventory(LotteryType.BIG_LOTTO)
    binding = next(item for item in bindings if item.strategy.strategy_id == strategy_id)
    assert binding.strategy.min_history == minimum
    replay = BigLottoReplayAdapter((binding,))
    controller = HistoricalReplayController(replay)
    for count in range(1, minimum):
        record = controller._generate_cell(binding.strategy, _DRAWS[count], _DRAWS[:count])
        assert record.status is ReplayCellStatus.NOT_ELIGIBLE
        assert record.reason == f"INSUFFICIENT_CAUSAL_HISTORY_REQUIRED_{minimum}_GOT_{count}"
    target = ReplayDraw(LotteryType.BIG_LOTTO, "96000010", date(2007, 2, 2), (1, 2, 3, 4, 5, 6), 7)
    record = controller._generate_cell(binding.strategy, target, _DRAWS[:minimum])
    assert record.status is ReplayCellStatus.COMPLETE


def test_unrelated_disjoint_replay_minimums_remain_unchanged() -> None:
    bindings, _ = native_strategy_inventory(LotteryType.BIG_LOTTO)
    disjoint = {b.strategy.strategy_id: b.strategy.min_history for b in bindings
                if b.strategy.strategy_id.endswith("__disjoint_repair_v1")}
    assert len(disjoint) == 8
    assert sorted(disjoint.values()) == [1, 1, 1, 1, 1, 1, 3, 9]
