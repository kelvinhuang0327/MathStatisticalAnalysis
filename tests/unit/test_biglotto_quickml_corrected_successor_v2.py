from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest

from lottolab.application.historical_replay_adapters import (
    BigLottoReplayAdapter,
    ReplayStrategyBinding,
    binding_from_implementation,
)
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.use_cases.replay_backfill import BackfillSelection, ReplayBackfill
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore
from lottolab.strategies.adapters.base import CausalDrawRow
from lottolab.strategies.adapters.biglotto_quickml_corrected_successor import (
    BigLottoQuickMlCorrectedSuccessorAdapter,
)
from lottolab.strategies.adapters.biglotto_quickml_corrected_successor_v2 import (
    BigLottoQuickMlCorrectedSuccessorV2Adapter,
)
from lottolab.strategies.adapters.biglotto_wave12 import Wave12FrozenSourceError


def _hybrid_overlap_history() -> tuple[CausalDrawRow, ...]:
    """Create history where number 1 is both the hottest and coldest pick."""

    recent_first: list[tuple[int, ...]] = []
    for block in range(8):
        start = 2 + block * 6
        recent_first.append(tuple(range(start, start + 6)))
    recent_first.append(tuple(range(2, 8)))
    for block in range(21):
        start = (block * 5) % 48
        other_numbers = tuple(2 + ((start + offset) % 48) for offset in range(5))
        recent_first.append(tuple(sorted((*other_numbers, 1))))

    oldest_first = tuple(reversed(recent_first))
    start_date = date(2025, 1, 1)
    return tuple(
        CausalDrawRow(
            draw=str(100000001 + index),
            date=(start_date + timedelta(days=index)).isoformat(),
            numbers=tuple(sorted(numbers)),
        )
        for index, numbers in enumerate(oldest_first)
    )


def _synthetic_draws(future_numbers: tuple[int, ...]) -> tuple[ReplayDraw, ...]:
    start_date = date(2025, 2, 1)
    draws = [
        ReplayDraw(
            LotteryType.BIG_LOTTO,
            str(100001001 + index),
            start_date + timedelta(days=index),
            tuple(sorted(((index + step * 8) % 49) + 1 for step in range(6))),
            7,
        )
        for index in range(32)
    ]
    draws[-1] = ReplayDraw(
        LotteryType.BIG_LOTTO,
        draws[-1].draw_number,
        draws[-1].draw_date,
        future_numbers,
        8,
    )
    return tuple(draws)


def test_v2_repairs_duplicate_hot_cold_ticket_without_changing_v1() -> None:
    history = _hybrid_overlap_history()
    with pytest.raises(Wave12FrozenSourceError, match="FROZEN_SOURCE_INVALID_TICKET"):
        BigLottoQuickMlCorrectedSuccessorAdapter().get_bets(history, LotteryType.BIG_LOTTO)

    adapter = BigLottoQuickMlCorrectedSuccessorV2Adapter()
    bets = adapter.get_bets(history, LotteryType.BIG_LOTTO)
    assert len(bets) == 2
    assert all(
        len(ticket) == len(set(ticket)) == 6
        and all(type(number) is int and 1 <= number <= 49 for number in ticket)
        and ticket == tuple(sorted(ticket))
        for ticket in bets
    )
    assert bets == adapter.get_bets(history, LotteryType.BIG_LOTTO)
    assert adapter.strategy_id == "research_biglotto__quick_ml_corrected_successor_v2"
    assert adapter.strategy_version == "v2"
    assert adapter.provenance[-1] == "lineage_status:DISTINCT_DERIVATIVE_V2"


def test_v2_has_one_exact_native_binding_and_inventory_identity() -> None:
    strategy_id = "research_biglotto__quick_ml_corrected_successor_v2"
    bindings, accounts = native_strategy_inventory(LotteryType.BIG_LOTTO)
    matches = [binding for binding in bindings if binding.strategy.strategy_id == strategy_id]
    assert len(matches) == 1
    assert matches[0].strategy.strategy_version == "v2"
    assert matches[0].strategy.native_ticket_count == 2
    assert accounts[strategy_id]["status"] == "EXECUTABLE"


def test_v2_is_prefix_invariant_when_future_outcomes_change(tmp_path: Path) -> None:
    implementation = BigLottoQuickMlCorrectedSuccessorV2Adapter()
    binding = binding_from_implementation(implementation)
    target = _synthetic_draws((1, 2, 3, 4, 5, 6))[30]

    def predict(draws: tuple[ReplayDraw, ...], label: str) -> object:
        store = SQLiteBackfillStore(tmp_path / f"{label}.sqlite3")
        runner = ReplayBackfill(
            adapter=BigLottoReplayAdapter(
                (ReplayStrategyBinding(binding.strategy, implementation),)
            ),
            strategies=(binding.strategy,),
            draws=draws,
            source_identity="quickml-v2-prefix-invariance-fixture",
            store=store,
            execution_version="quickml-v2-prefix-test",
            source_history_provenance_status="UNKNOWN",
        )
        result = runner.execute(
            BackfillSelection(start_date=target.draw_date, end_date=target.draw_date)
        )
        assert result["valid_result_cells"] == 1
        rows = store.query()["items"]
        assert len(rows) == 1
        return rows[0]["predicted_tickets"]

    original = _synthetic_draws((1, 2, 3, 4, 5, 6))
    changed_future = _synthetic_draws((41, 42, 43, 44, 45, 46))
    assert original[30] == changed_future[30]
    assert original[31] != changed_future[31]
    assert predict(original, "original") == predict(changed_future, "changed-future")
