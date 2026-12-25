"""Read-only SQLite queries for the P638 current-universe official-prize ranking projection.

Distinct from ``p638_historical_repositories.py`` (the frozen 8-strategy
P638 Historical Results V2 database), from ``p638_all10_ranking_repositories.py``,
and from ``p638_all23_ranking_repositories.py``: this module reads the
current-universe ranking database built by ``p638_current_ranking_forwarder.py``,
whose strategy count grows across waves rather than being fixed.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from lottolab.application.p638_historical import (
    P638CurrentRankingPage,
    P638HistoricalResultsUnavailableError,
)
from lottolab.infrastructure.persistence.p638_bounded_ranking import (
    hidden_draw_count,
    recompute_rankings,
)
from lottolab.infrastructure.persistence.p638_current_ranking_schema import (
    P638CurrentRankingSchemaError,
    open_database,
    verify_schema_read_only,
)
from lottolab.infrastructure.persistence.selection_bound import read_selection_end

LATEST_RUN_TOKEN = "latest"


class SQLiteP638CurrentRankingQueryRepository:
    """Explicit-path, read-only implementation of the P638 current ranking query port.

    The current-universe ranking projection is built as one bounded
    analytical run rather than a continuously growing history, so callers
    may pass the reserved ``"latest"`` token instead of an exact ``run_id``
    to resolve the most recently completed run without a separate discovery
    endpoint.
    """

    def __init__(self, database: Path, *, selection_ends_path: Path | None = None) -> None:
        self._database = database
        self._selection_ends_path = selection_ends_path

    def list_rankings(self, run_id: str) -> P638CurrentRankingPage | None:
        try:
            selection_end = read_selection_end("POWER_LOTTO", self._selection_ends_path)
        except (OSError, ValueError, KeyError) as exc:
            raise P638HistoricalResultsUnavailableError(
                "selection-end boundary is unavailable"
            ) from exc
        if not _verify_available(self._database):
            return None
        with _read_only_connection(self._database) as connection:
            resolved_run_id = self._resolve_run_id(connection, run_id)
            if resolved_run_id is None:
                return None
            run_id = resolved_run_id
            fingerprint_row = connection.execute(
                "SELECT strategy_set_fingerprint FROM p638_current_run WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if fingerprint_row is None:
                return None
            items = recompute_rankings(connection, "p638_current", run_id, selection_end)
            hidden = hidden_draw_count(connection, "p638_current", run_id, selection_end)
        return P638CurrentRankingPage(
            run_id=run_id,
            strategy_set_fingerprint=str(fingerprint_row[0]),
            items=items,
            selection_end_draw_id=str(selection_end),
            hidden_draw_count=hidden,
        )

    @staticmethod
    def _resolve_run_id(connection: sqlite3.Connection, run_id: str) -> str | None:
        if run_id == LATEST_RUN_TOKEN:
            row = connection.execute(
                "SELECT run_id FROM p638_current_run "
                "ORDER BY completed_at DESC, run_id DESC LIMIT 1"
            ).fetchone()
            return None if row is None else str(row[0])
        row = connection.execute(
            "SELECT 1 FROM p638_current_run WHERE run_id = ?", (run_id,)
        ).fetchone()
        return run_id if row is not None else None


def _verify_available(database: Path) -> bool:
    try:
        return verify_schema_read_only(database)
    except (P638CurrentRankingSchemaError, sqlite3.Error) as exc:
        raise P638HistoricalResultsUnavailableError(
            "P638 current-universe ranking storage failed schema verification"
        ) from exc


@contextmanager
def _read_only_connection(database: Path) -> Generator[sqlite3.Connection]:
    try:
        with open_database(database, read_only=True) as connection:
            yield connection
    except (P638CurrentRankingSchemaError, sqlite3.Error) as exc:
        raise P638HistoricalResultsUnavailableError(
            "P638 current-universe ranking storage is unavailable"
        ) from exc


__all__ = ["LATEST_RUN_TOKEN", "SQLiteP638CurrentRankingQueryRepository"]
