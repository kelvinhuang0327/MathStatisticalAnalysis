"""Manifest scope and cancellable coverage queries for replay history pages."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Callable
from datetime import date
from typing import Any, cast

from lottolab.application.holdout.promotion import selection_upper_bound
from lottolab.infrastructure.persistence.replay_backfill_store import (
    JsonObject,
    SQLiteBackfillStore,
)
from lottolab.infrastructure.persistence.replay_history_selection_end import (
    ReplayHistoryPageStore,
)


class CoverageQueryInterrupted(RuntimeError):
    """Raised when a coverage query reaches its time limit or is cancelled."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _coverage_scope(
    store: SQLiteBackfillStore,
    lottery_type: str,
    *,
    run_id: str | None,
    strategy_id: str | None,
    from_date: str | None,
    to_date: str | None,
    period: int | None,
) -> tuple[str | None, list[str], list[str], JsonObject]:
    if period not in {None, 50, 300, 750}:
        raise ValueError("period must be 50, 300, 750, or ALL")
    if from_date is not None:
        date.fromisoformat(from_date)
    if to_date is not None:
        date.fromisoformat(to_date)
    if from_date and to_date and from_date > to_date:
        raise ValueError("invalid date range")

    selected_run_id = run_id or store.latest_run_id(lottery_type)
    bound = selection_upper_bound(lottery_type)
    if selected_run_id is None:
        return None, [], [], {
            "lottery_type": lottery_type,
            "expected_strategy_count": 0,
            "expected_target_count": 0,
            "expected_cell_count": 0,
            "run_id": None,
            "selection_end_draw_id": bound,
            "hidden_after_selection_count": 0,
        }

    manifest = store.run_manifest(selected_run_id)
    if manifest.get("lottery_type") != lottery_type:
        raise ValueError("run lottery type does not match query")
    scope_reader = getattr(store, "coverage_scope_target_ids", None)
    if not callable(scope_reader):
        scope_reader = getattr(store, "_scope_target_ids", None)
    if not callable(scope_reader):
        raise TypeError("coverage store does not expose target scope")
    target_ids = cast(Callable[..., list[str]], scope_reader)(
        selected_run_id,
        lottery_type,
        manifest,
        from_date=from_date,
        to_date=to_date,
        period=period,
    )

    raw_strategies = manifest.get("strategies", [])
    if type(raw_strategies) is not list:
        raise ValueError("run manifest strategy list is invalid")
    strategy_ids: list[str] = []
    for raw_strategy in cast(list[object], raw_strategies):
        if type(raw_strategy) is not dict:
            raise ValueError("run manifest strategy identity is invalid")
        strategy = cast(dict[str, object], raw_strategy)
        selected_strategy_id = strategy.get("strategy_id")
        if type(selected_strategy_id) is not str:
            raise ValueError("run manifest strategy identity is invalid")
        if strategy_id is None or selected_strategy_id == strategy_id:
            strategy_ids.append(selected_strategy_id)

    hidden_after_selection = (
        store.selection_scope(lottery_type, selected_run_id)[1]
        if isinstance(store, ReplayHistoryPageStore)
        else 0
    )
    expected_target_count = len(target_ids)
    expected_strategy_count = len(strategy_ids)
    summary: JsonObject = {
        "lottery_type": lottery_type,
        "expected_strategy_count": expected_strategy_count,
        "expected_target_count": expected_target_count,
        "expected_cell_count": expected_target_count * expected_strategy_count,
        "run_id": selected_run_id,
        "selection_end_draw_id": bound,
        "hidden_after_selection_count": hidden_after_selection,
    }
    return selected_run_id, target_ids, strategy_ids, summary


def replay_history_coverage_summary(
    store: SQLiteBackfillStore,
    lottery_type: str,
    *,
    run_id: str | None = None,
    strategy_id: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    period: int | None = None,
) -> JsonObject:
    """Return expected scope from the Run manifest without reading cell status."""
    _, _, _, summary = _coverage_scope(
        store,
        lottery_type,
        run_id=run_id,
        strategy_id=strategy_id,
        from_date=from_date,
        to_date=to_date,
        period=period,
    )
    return summary


def replay_history_coverage(
    store: SQLiteBackfillStore,
    lottery_type: str,
    *,
    run_id: str | None = None,
    strategy_id: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    period: int | None = None,
    cancellation_event: threading.Event | None = None,
    timeout_seconds: float | None = None,
) -> JsonObject:
    """Return exact status counts, interrupting SQLite when cancelled or timed out."""
    deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
    selected_run_id, target_ids, strategy_ids, summary = _coverage_scope(
        store,
        lottery_type,
        run_id=run_id,
        strategy_id=strategy_id,
        from_date=from_date,
        to_date=to_date,
        period=period,
    )

    def interruption_reason() -> str | None:
        if cancellation_event is not None and cancellation_event.is_set():
            return "cancelled"
        if deadline is not None and time.monotonic() >= deadline:
            return "timeout"
        return None

    reason = interruption_reason()
    if reason is not None:
        raise CoverageQueryInterrupted(reason)

    statuses: dict[str, int] = {}
    strategy_counts: dict[str, int] = {}
    if selected_run_id is not None and target_ids and strategy_ids:
        placeholders = ",".join("?" for _ in target_ids)
        clauses = [
            "r.run_id=?",
            "c.lottery_type=?",
            f"c.target_draw_id IN ({placeholders})",
        ]
        params: list[Any] = [selected_run_id, lottery_type, *target_ids]
        if strategy_id is not None:
            clauses.append("c.strategy_id=?")
            params.append(strategy_id)
        where = " AND ".join(clauses)
        if strategy_id is None:
            source_tables = (
                "FROM replay_backfill_run_cells r "
                "CROSS JOIN replay_backfill_cells c "
            )
            cell_join = "r.cell_identity=c.cell_identity"
        else:
            source_tables = (
                "FROM replay_backfill_cells c "
                "CROSS JOIN replay_backfill_run_cells r "
            )
            cell_join = "c.cell_identity=r.cell_identity"
        try:
            with store.read_connection() as connection:
                if cancellation_event is not None or deadline is not None:
                    connection.set_progress_handler(
                        lambda: 1 if interruption_reason() is not None else 0,
                        1000,
                    )
                try:
                    statuses = dict(
                        connection.execute(
                            "SELECT c.execution_status,COUNT(*) "
                            f"{source_tables}WHERE {cell_join} AND {where} "
                            "GROUP BY c.execution_status",
                            params,
                        )
                    )
                    reason = interruption_reason()
                    if reason is not None:
                        raise CoverageQueryInterrupted(reason)
                    strategy_counts = dict(
                        connection.execute(
                            "SELECT c.strategy_id,COUNT(*) "
                            f"{source_tables}WHERE {cell_join} AND {where} "
                            "AND c.execution_status='COMPLETE' "
                            "GROUP BY c.strategy_id",
                            params,
                        )
                    )
                except sqlite3.OperationalError as error:
                    reason = interruption_reason()
                    if reason is not None:
                        raise CoverageQueryInterrupted(reason) from error
                    raise
                finally:
                    if cancellation_event is not None or deadline is not None:
                        connection.set_progress_handler(None, 0)
        except CoverageQueryInterrupted:
            raise

    expected_target_count = int(summary["expected_target_count"])
    expected_cell_count = int(summary["expected_cell_count"])
    completed = statuses.get("COMPLETE", 0)
    failed = statuses.get("FAILED", 0) + statuses.get("PARTIAL", 0)
    closed = sum(
        statuses.get(status, 0) for status in ("NOT_ELIGIBLE", "TYPED_CLOSURE", "MISSING")
    )
    result: JsonObject = {
        **summary,
        "completed_cell_count": completed,
        "failed_cell_count": failed,
        "closed_cell_count": closed,
        "complete_coverage_percent": (
            100.0 * completed / expected_cell_count if expected_cell_count else 0.0
        ),
        "missing_strategy_ids": sorted(
            selected_strategy_id
            for selected_strategy_id in strategy_ids
            if strategy_counts.get(selected_strategy_id, 0) < expected_target_count
        ),
    }
    reason = interruption_reason()
    if reason is not None:
        raise CoverageQueryInterrupted(reason)
    return result
