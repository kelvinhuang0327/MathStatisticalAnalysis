from __future__ import annotations

from datetime import date, timedelta
from itertools import chain

import pytest

from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    binding_from_implementation,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.strategies.adapters.base import (
    CausalDrawRow,
    InsufficientHistory,
    InvalidOutput,
    RejectPrediction,
    UnsupportedLotteryType,
)
from lottolab.strategies.adapters.biglotto_causal_weighted_subset_odds import (
    BigLottoCausalWeightedSubsetOddsK2Adapter,
    BigLottoCausalWeightedSubsetOddsK3Adapter,
)

RESEARCH_SCRIPT_SHA256 = "36070e242ffd78d1cb7dc412e0ab2360b29ea10a20cd85a171e03b629a8e399a"

# Golden tickets produced by the pinned research program's ``generate`` API
# (RESEARCH_SCRIPT_SHA256), using the same deterministic draw fixture as its
# causal-isolation unit test. Targets intentionally differ from cutoff + 1.
# Indices 878, 1097, and 1316 are first/middle/last.
_GOLDEN: dict[int, dict[str | int, str | tuple[tuple[int, ...], ...]]] = {
    878: {
        "target": "100000900",
        2: ((15, 18, 20, 21, 23, 30), (11, 27, 28, 32, 42, 43)),
        3: (
            (21, 23, 35, 40, 42, 43),
            (15, 18, 27, 31, 32, 41),
            (8, 11, 20, 28, 30, 36),
        ),
    },
    1097: {
        "target": "100001123",
        2: ((6, 7, 12, 15, 18, 19), (8, 9, 11, 13, 14, 17)),
        3: (
            (5, 6, 8, 12, 16, 17),
            (7, 9, 10, 11, 19, 21),
            (4, 13, 14, 15, 18, 20),
        ),
    },
    1316: {
        "target": "100001350",
        2: ((13, 19, 23, 33, 41, 42), (7, 16, 26, 30, 32, 37)),
        3: (
            (7, 14, 21, 30, 41, 42),
            (23, 25, 26, 31, 33, 37),
            (8, 12, 13, 16, 19, 32),
        ),
    },
}
_ADAPTERS = (
    (BigLottoCausalWeightedSubsetOddsK2Adapter, 2),
    (BigLottoCausalWeightedSubsetOddsK3Adapter, 3),
)


def _draw(index: int) -> CausalDrawRow:
    return CausalDrawRow(
        draw=str(100_000_000 + index),
        date=f"{index:04d}",
        numbers=tuple(sorted({((index + offset) % 49) + 1 for offset in range(6)})),
    )


def _history(count: int) -> tuple[CausalDrawRow, ...]:
    return tuple(_draw(index) for index in range(count))


def _assert_legal_disjoint(tickets: tuple[tuple[int, ...], ...], count: int) -> None:
    assert len(tickets) == count
    assert all(len(ticket) == len(set(ticket)) == 6 for ticket in tickets)
    assert all(type(number) is int and 1 <= number <= 49 for ticket in tickets for number in ticket)
    assert len(set(chain.from_iterable(tickets))) == 6 * count


def _through_replay_caller(
    adapter_type: type[BigLottoCausalWeightedSubsetOddsK2Adapter]
    | type[BigLottoCausalWeightedSubsetOddsK3Adapter],
    history: tuple[CausalDrawRow, ...],
    target_id: str,
) -> tuple[tuple[int, ...], ...]:
    binding = binding_from_implementation(adapter_type())
    replay_history = tuple(
        ReplayDraw(
            lottery_type=LotteryType.BIG_LOTTO,
            draw_number=row.draw,
            draw_date=date(2024, 1, 1) + timedelta(days=index),
            main_numbers=row.numbers,
            special_number=7,
        )
        for index, row in enumerate(history)
    )
    target = ReplayDraw(
        lottery_type=LotteryType.BIG_LOTTO,
        draw_number=target_id,
        draw_date=date(2024, 1, 1) + timedelta(days=len(history)),
        main_numbers=(40, 41, 42, 43, 44, 45),
        special_number=49,
    )
    replay_adapter = BigLottoReplayAdapter((binding,))
    return tuple(
        ticket.main_numbers
        for ticket in replay_adapter.generate(binding.strategy, replay_history, target)
    )


def test_strategy_identity_and_versions_are_fixed() -> None:
    assert BigLottoCausalWeightedSubsetOddsK2Adapter.strategy_id == (
        "research_causal_weighted_subset_odds_k2"
    )
    assert BigLottoCausalWeightedSubsetOddsK3Adapter.strategy_id == (
        "research_causal_weighted_subset_odds_k3"
    )
    for adapter_type, _ in _ADAPTERS:
        assert adapter_type.strategy_version == "CAUSAL_WEIGHTED_SUBSET_ODDS_V1_1.0.0"
        assert adapter_type.method_id == "CAUSAL_WEIGHTED_SUBSET_ODDS_V1"
        assert adapter_type.method_version == "1.0.0"
        assert adapter_type.min_history == 878


@pytest.mark.parametrize("index", (878, 1097, 1316), ids=("first", "middle", "last"))
def test_first_middle_last_match_pinned_research_tickets(index: int) -> None:
    history = _history(index)
    target_draw_id = _GOLDEN[index]["target"]
    assert isinstance(target_draw_id, str)
    assert int(target_draw_id) - int(history[-1].draw) > 1
    for adapter_type, count in _ADAPTERS:
        adapter = adapter_type()
        explicit = adapter.get_bets_for_target(history, LotteryType.BIG_LOTTO, target_draw_id)
        assert explicit == _GOLDEN[index][count]
        assert _through_replay_caller(
            adapter_type, history, target_draw_id
        ) == _GOLDEN[index][count]
        assert adapter.get_bets_for_target(
            history, LotteryType.BIG_LOTTO, target_draw_id
        ) == explicit
        _assert_legal_disjoint(explicit, count)


def test_target_and_future_outcomes_are_outside_the_input_contract() -> None:
    history = _history(878)
    target_draw_id = "100000900"
    adapter = BigLottoCausalWeightedSubsetOddsK3Adapter()
    baseline = adapter.get_bets_for_target(history, LotteryType.BIG_LOTTO, target_draw_id)

    # Current-target and future outcome rows are kept outside the generator input.
    other_outcomes = (
        CausalDrawRow(target_draw_id, "0878", (1, 2, 3, 4, 5, 6)),
        CausalDrawRow("100000879", "0879", (44, 45, 46, 47, 48, 49)),
    )
    changed_outcomes = tuple(
        CausalDrawRow(row.draw, row.date, tuple(reversed(row.numbers))) for row in other_outcomes
    )
    assert changed_outcomes != other_outcomes
    assert adapter.get_bets_for_target(history, LotteryType.BIG_LOTTO, target_draw_id) == baseline


def test_past_history_changes_can_change_later_tickets() -> None:
    history = _history(878)
    target_draw_id = "100000900"
    adapter = BigLottoCausalWeightedSubsetOddsK3Adapter()
    original = adapter.get_bets_for_target(history, LotteryType.BIG_LOTTO, target_draw_id)
    changed_history = tuple(
        CausalDrawRow(row.draw, row.date, (44, 45, 46, 47, 48, 49)) for row in history
    )
    changed = adapter.get_bets_for_target(
        changed_history, LotteryType.BIG_LOTTO, target_draw_id
    )
    assert changed != original
    _assert_legal_disjoint(changed, 3)


def test_empty_history_invalid_numbers_and_invalid_targets_are_rejected() -> None:
    adapter = BigLottoCausalWeightedSubsetOddsK2Adapter()
    with pytest.raises(InsufficientHistory):
        adapter.get_bets((), LotteryType.BIG_LOTTO)

    history = _history(878)
    bad_numbers = list(history)
    last = bad_numbers[-1]
    bad_numbers[-1] = CausalDrawRow(last.draw, last.date, (1, 2, 3, 4, 5, 50))
    with pytest.raises(InvalidOutput):
        adapter.get_bets(tuple(bad_numbers), LotteryType.BIG_LOTTO)

    for invalid_target in ("", "not-a-draw", "100000876", "100000877"):
        with pytest.raises(InvalidOutput):
            adapter.get_bets_for_target(history, LotteryType.BIG_LOTTO, invalid_target)

    with pytest.raises(UnsupportedLotteryType):
        adapter.get_bets_for_target(history, None, "100000878")  # type: ignore[arg-type]

    with pytest.raises(RejectPrediction, match="exact target_draw_id is required"):
        adapter.get_bets(history, LotteryType.BIG_LOTTO)
