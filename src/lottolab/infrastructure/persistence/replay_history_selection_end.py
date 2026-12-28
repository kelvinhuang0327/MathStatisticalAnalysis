"""Replay history queries constrained to each lottery's selection end."""

from __future__ import annotations

import json
from datetime import date
from typing import Any, cast

from lottolab.application.holdout.promotion import selection_upper_bound
from lottolab.domain.historical_replay import (
    SourceHistoryProvenanceStatus,
    parse_source_history_provenance_status,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    JsonObject,
    SQLiteBackfillStore,
)


class ReplayHistoryPageStore(SQLiteBackfillStore):
    """Limit scoped targets before applying recent-period selection."""

    def coverage_scope_target_ids(
        self,
        run_id: str,
        lottery_type: str,
        manifest: JsonObject,
        *,
        from_date: str | None,
        to_date: str | None,
        period: int | None,
    ) -> list[str]:
        """Expose the page's cutoff-aware scope to the coverage query module."""
        return self._scope_target_ids(
            run_id,
            lottery_type,
            manifest,
            from_date=from_date,
            to_date=to_date,
            period=period,
        )

    def selection_scope(self, lottery_type: str, run_id: str | None) -> tuple[int, int]:
        """Return the configured end and number of run targets hidden after it."""
        bound = selection_upper_bound(lottery_type)
        if run_id is None:
            return bound, 0
        manifest = self.run_manifest(run_id)
        raw_targets = manifest.get("targets")
        if type(raw_targets) is not list:
            raw_ids = manifest.get("target_draw_ids")
            if type(raw_ids) is not list:
                return bound, 0
            return bound, sum(
                parsed > bound
                for draw_id in cast(list[object], raw_ids)
                if (parsed := _draw_number(draw_id)) is not None
            )
        hidden = 0
        for raw_target in cast(list[object], raw_targets):
            if not isinstance(raw_target, dict):
                continue
            target = cast(dict[str, object], raw_target)
            draw_id = target.get("draw_number")
            parsed = _draw_number(draw_id)
            if parsed is not None and parsed > bound:
                hidden += 1
        return bound, hidden

    def _scope_target_ids(
        self,
        run_id: str,
        lottery_type: str,
        manifest: JsonObject,
        *,
        from_date: str | None,
        to_date: str | None,
        period: int | None,
    ) -> list[str]:
        bound = selection_upper_bound(lottery_type)
        scoped = super()._scope_target_ids(
            run_id,
            lottery_type,
            manifest,
            from_date=from_date,
            to_date=to_date,
            period=None,
        )
        visible = [draw_id for draw_id in scoped if int(draw_id) <= bound]
        return visible if period is None else visible[:period]

    def query(
        self,
        *,
        run_id: str | None = None,
        lottery_type: str | None = None,
        strategy_id: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        target_draw_id: str | None = None,
        execution_status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> JsonObject:
        """Exclude post-selection targets inside SQL before counting and paging."""
        if not 1 <= limit <= 200 or offset < 0:
            raise ValueError("invalid pagination")
        if start_date is not None:
            date.fromisoformat(start_date)
        if end_date is not None:
            date.fromisoformat(end_date)
        if start_date and end_date and start_date > end_date:
            raise ValueError("invalid date range")
        clauses = ["1=1"]
        params: list[Any] = []
        for column, value, op in (
            ("lottery_type", lottery_type, "="),
            ("strategy_id", strategy_id, "="),
            ("target_draw_date", start_date, ">="),
            ("target_draw_date", end_date, "<="),
            ("target_draw_id", target_draw_id, "="),
            ("execution_status", execution_status, "="),
        ):
            if value is not None:
                clauses.append(f"c.{column}{op}?")
                params.append(value)
        if run_id is not None:
            clauses.append(
                "EXISTS(SELECT 1 FROM replay_backfill_run_cells r "
                "WHERE r.cell_identity=c.cell_identity AND r.run_id=?)"
            )
            params.append(run_id)
        where = " AND ".join(clauses)
        lotteries = (lottery_type,) if lottery_type else ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
        after_end = " OR ".join(
            "(c.lottery_type=? AND CAST(c.target_draw_id AS INTEGER)>?)" for _ in lotteries
        )
        end_params = [
            value for lottery in lotteries for value in (lottery, selection_upper_bound(lottery))
        ]
        with self._connect() as connection:
            connection.execute("BEGIN")
            matched, hidden = connection.execute(
                f"SELECT COUNT(*),COALESCE(SUM({after_end}),0) "
                f"FROM replay_backfill_cells c WHERE {where}",
                (*end_params, *params),
            ).fetchone()
            rows = connection.execute(
                f"SELECT c.payload_json FROM replay_backfill_cells c WHERE {where} "
                f"AND NOT ({after_end}) "
                "ORDER BY c.target_draw_date,CAST(c.target_draw_id AS INTEGER),c.strategy_id,"
                "c.strategy_version,c.cell_identity LIMIT ? OFFSET ?",
                (*params, *end_params, limit, offset),
            ).fetchall()
        items: list[JsonObject] = []
        for row in rows:
            decoded: object = json.loads(row[0])
            if not isinstance(decoded, dict):
                raise ValueError("persisted replay result payload is invalid")
            payload = cast(JsonObject, decoded)
            payload["source_history_provenance_status"] = parse_source_history_provenance_status(
                payload.get(
                    "source_history_provenance_status",
                    SourceHistoryProvenanceStatus.UNKNOWN.value,
                )
            ).value
            items.append(payload)
        return {
            "items": items,
            "total_count": matched - hidden,
            "limit": limit,
            "offset": offset,
            "selection_end_draw_id": (
                selection_upper_bound(lottery_type) if lottery_type else None
            ),
            "hidden_after_selection_count": hidden,
        }

    def k3_comparison_payloads(
        self, run_id: str, new_strategy_id: str, old_strategy_id: str
    ) -> tuple[list[JsonObject], list[JsonObject]]:
        """Remove post-selection targets from the legacy fixed K3 comparison."""
        candidates, originals = super().k3_comparison_payloads(
            run_id, new_strategy_id, old_strategy_id
        )
        bound = selection_upper_bound("BIG_LOTTO")

        def visible(rows: list[JsonObject]) -> list[JsonObject]:
            return [row for row in rows if int(row["identity"]["target_draw_id"]) <= bound]

        return visible(candidates), visible(originals)


def _draw_number(value: object) -> int | None:
    if isinstance(value, (int, str)):
        try:
            return int(value)
        except ValueError:
            return None
    return None
