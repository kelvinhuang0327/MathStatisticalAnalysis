# pyright: reportPrivateUsage=false

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from pathlib import Path

import pytest

from lottolab.application.use_cases.replay_backfill import (
    BackfillSelection,
    ReplayBackfill,
    _OutcomeBlindAdapter,
    _replay_cell_semantics_match,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import (
    ReplayBehavior,
    ReplayDraw,
    ReplayEvaluation,
    ReplayStrategy,
    ReplayTicket,
)
from lottolab.domain.prize_evaluation import evaluate_historical_lottery_prize
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore


class TicketAdapter:
    lottery_type: LotteryType

    def __init__(self, *, actual_ticket_count: int = 5) -> None:
        self.lottery_type = LotteryType.BIG_LOTTO
        self.actual_ticket_count = actual_ticket_count
        self.generate_calls = 0

    def generate(
        self,
        strategy: ReplayStrategy,
        history: tuple[ReplayDraw, ...],
        target: ReplayDraw,
    ) -> tuple[ReplayTicket, ...]:
        del strategy, history, target
        self.generate_calls += 1
        return tuple(
            ReplayTicket(position, (1, 2, 3, 4, 5, 5 + position))
            for position in range(1, self.actual_ticket_count + 1)
        )

    def evaluate(
        self,
        strategy: ReplayStrategy,
        ticket: ReplayTicket,
        target: ReplayDraw,
    ) -> ReplayEvaluation:
        del strategy
        outcome = evaluate_historical_lottery_prize(
            lottery_type=target.lottery_type,
            target_draw_id=target.draw_number,
            predicted_main_numbers=ticket.main_numbers,
            predicted_special_number=ticket.special_number,
            winning_main_numbers=target.main_numbers,
            winning_special_number=target.special_number,
        )
        return ReplayEvaluation(
            zone1_hits=outcome.zone1_hits,
            zone2_hit=outcome.zone2_hit,
            is_winner=outcome.is_winner,
            prize_tier=outcome.prize_tier,
            historical_rule_id=outcome.historical_rule_id,
            scorer_version=outcome.scorer_version,
            prize_rule_version=outcome.prize_rule_version,
        )


class VariableBudgetAdapter(TicketAdapter):
    def __init__(self, *, expected_ticket_count: int = 5, actual_ticket_count: int = 5) -> None:
        super().__init__(actual_ticket_count=actual_ticket_count)
        self.expected_ticket_count = expected_ticket_count

    def expected_native_ticket_count(
        self,
        strategy: ReplayStrategy,
        history: tuple[ReplayDraw, ...],
        target: ReplayDraw,
    ) -> int:
        del strategy, history, target
        return self.expected_ticket_count


class FixedBudgetAdapter(TicketAdapter):
    """Legacy fixed-K adapter: no per-target count resolver is supplied."""


def _draws() -> tuple[ReplayDraw, ...]:
    return tuple(
        ReplayDraw(
            LotteryType.BIG_LOTTO,
            str(100000001 + index),
            date(2024, 1, 1) + timedelta(days=index),
            (1, 2, 3, 4, 5, 6),
            7,
        )
        for index in range(4)
    )


def _worker(
    store: SQLiteBackfillStore,
    adapter: TicketAdapter,
    *,
    native_ticket_count: int = 10,
    fingerprint: str = "fingerprint-v1",
) -> ReplayBackfill:
    strategy = ReplayStrategy(
        "variable-budget-test-strategy",
        "Variable budget test strategy",
        "strategy-v1",
        ReplayBehavior.DETERMINISTIC,
        native_ticket_count,
        0,
        fingerprint=fingerprint,
    )
    return ReplayBackfill(
        adapter=adapter,
        strategies=(strategy,),
        draws=_draws(),
        source_identity="variable-budget-test-source-v1",
        store=store,
        execution_version="execution-v1",
    )


def _store(tmp_path: Path, name: str) -> SQLiteBackfillStore:
    return SQLiteBackfillStore(tmp_path / f"{name}.sqlite3")


def test_complete_variable_budget_result_is_reused_at_the_same_target_count(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, "complete-variable-k")
    first_adapter = VariableBudgetAdapter(actual_ticket_count=5)
    first = _worker(store, first_adapter)

    first_summary = first.execute(BackfillSelection(latest=1))
    assert first_summary["newly_calculated_count"] == 1
    assert first_adapter.generate_calls == 1

    second_adapter = VariableBudgetAdapter(expected_ticket_count=5, actual_ticket_count=5)
    second = _worker(store, second_adapter)
    second_summary = second.execute(BackfillSelection(latest=1))

    assert second_summary["existing_skipped_count"] == 1
    assert second_summary["newly_calculated_count"] == 0
    assert second_adapter.generate_calls == 0
    with sqlite3.connect(store.database.as_uri() + "?mode=ro", uri=True) as connection:
        assert connection.execute("SELECT count(*) FROM replay_backfill_cells").fetchone()[0] == 1


def test_non_complete_variable_budget_result_uses_batch_identity_without_false_conflict(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path, "failed-variable-k")
    first_adapter = VariableBudgetAdapter(expected_ticket_count=5, actual_ticket_count=4)
    first = _worker(store, first_adapter)

    first_summary = first.execute(BackfillSelection(latest=1))
    assert first_summary["failed_count"] == 1
    assert first_adapter.generate_calls == 1

    second_adapter = VariableBudgetAdapter(expected_ticket_count=5, actual_ticket_count=5)
    second = _worker(store, second_adapter)
    second_summary = second.execute(BackfillSelection(latest=1))

    assert second_summary["existing_skipped_count"] == 1
    assert second_summary["newly_calculated_count"] == 0
    assert second_adapter.generate_calls == 0


def test_zero_ticket_run_keeps_prize_rule_version_unknown(tmp_path: Path) -> None:
    store = _store(tmp_path, "zero-ticket")
    adapter = VariableBudgetAdapter(expected_ticket_count=5, actual_ticket_count=0)
    engine = _worker(store, adapter)

    result = engine.execute(BackfillSelection(latest=1))

    assert result["failed_count"] == 1
    assert result["newly_calculated_count"] == 1
    assert adapter.generate_calls == 1
    assert store.run_manifest(result["run_id"])["prize_rule_version"] is None
    (cell,) = store.query(run_id=result["run_id"])["items"]
    assert cell["execution_status"] == "FAILED"
    assert cell["predicted_tickets"] == []
    assert cell["hit_details"] == []


def test_complete_variable_budget_count_change_still_conflicts(tmp_path: Path) -> None:
    store = _store(tmp_path, "complete-variable-k-change")
    first = _worker(store, VariableBudgetAdapter(expected_ticket_count=5))
    first.execute(BackfillSelection(latest=1))

    second_adapter = VariableBudgetAdapter(expected_ticket_count=4, actual_ticket_count=4)
    second = _worker(store, second_adapter)
    with pytest.raises(ValueError, match=r"CONFLICT.*expected_native_ticket_count"):
        second.execute(BackfillSelection(latest=1))
    assert second_adapter.generate_calls == 0


def test_batch_variable_budget_count_change_still_conflicts(tmp_path: Path) -> None:
    store = _store(tmp_path, "batch-variable-k-change")
    first = _worker(
        store,
        VariableBudgetAdapter(expected_ticket_count=5, actual_ticket_count=4),
    )
    first_summary = first.execute(BackfillSelection(latest=1))
    assert first_summary["failed_count"] == 1

    second_adapter = VariableBudgetAdapter(expected_ticket_count=4, actual_ticket_count=4)
    second = _worker(store, second_adapter)
    with pytest.raises(ValueError, match=r"CONFLICT.*expected_native_ticket_count"):
        second.execute(BackfillSelection(latest=1))
    assert second_adapter.generate_calls == 0


def test_fixed_budget_count_change_still_conflicts_before_generation(tmp_path: Path) -> None:
    store = _store(tmp_path, "fixed-k-conflict")
    first = _worker(store, FixedBudgetAdapter(actual_ticket_count=5), native_ticket_count=5)
    first.execute(BackfillSelection(latest=1))

    second_adapter = FixedBudgetAdapter(actual_ticket_count=10)
    second = _worker(store, second_adapter, native_ticket_count=10)
    with pytest.raises(ValueError, match=r"CONFLICT.*expected_native_ticket_count"):
        second.execute(BackfillSelection(latest=1))
    assert second_adapter.generate_calls == 0


def test_fingerprint_mismatch_still_conflicts_for_variable_budget_reuse(tmp_path: Path) -> None:
    store = _store(tmp_path, "fingerprint-conflict")
    first = _worker(store, VariableBudgetAdapter(actual_ticket_count=5))
    first.execute(BackfillSelection(latest=1))

    second_adapter = VariableBudgetAdapter(actual_ticket_count=5)
    second = _worker(store, second_adapter, fingerprint="fingerprint-v2")
    with pytest.raises(ValueError, match=r"CONFLICT.*fingerprint"):
        second.execute(BackfillSelection(latest=1))
    assert second_adapter.generate_calls == 0


def test_resolver_and_reuse_gate_reject_ticket_count_above_strategy_maximum() -> None:
    strategy = ReplayStrategy(
        "variable-budget-test-strategy",
        "Variable budget test strategy",
        "strategy-v1",
        ReplayBehavior.DETERMINISTIC,
        10,
        0,
        fingerprint="fingerprint-v1",
    )
    adapter = VariableBudgetAdapter(expected_ticket_count=11, actual_ticket_count=11)
    draws = _draws()
    history = draws[:-1]
    target = draws[-1]

    with pytest.raises(ValueError, match="invalid native ticket count"):
        _OutcomeBlindAdapter(adapter).expected_native_ticket_count(strategy, history, target)

    previous = {
        "strategy_fingerprint": "fingerprint-v1",
        "expected_native_ticket_count": 11,
    }
    assert not _replay_cell_semantics_match(
        previous,
        strategy,
        expected_native_ticket_count=11,
    )
