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

    def latest_run_id(self, lottery_type: str) -> str | None:
        """Find the newest history run without decoding every persisted manifest."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT run_id FROM replay_backfill_runs "
                "WHERE json_extract(manifest_json, '$.lottery_type')=? "
                "AND json_type(manifest_json, '$.reference_projection') IS NULL "
                "ORDER BY created_at DESC,run_id LIMIT 1",
                (lottery_type,),
            ).fetchone()
        return None if row is None else str(row[0])

    def run_listing_index(self, lottery_type: str | None) -> list[tuple[str, str]]:
        """Return the small stable identity snapshot used to validate list cursors."""
        where = ""
        parameters: tuple[object, ...] = ()
        if lottery_type is not None:
            where = "WHERE json_extract(manifest_json, '$.lottery_type')=? "
            parameters = (lottery_type,)
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT run_id,created_at FROM replay_backfill_runs "
                + where
                + "ORDER BY created_at DESC,run_id",
                parameters,
            ).fetchall()
        return [(str(run_id), str(created_at)) for run_id, created_at in rows]

    def run_listing_page(
        self, lottery_type: str | None, *, offset: int, limit: int
    ) -> list[JsonObject]:
        """Load compact manifest fields and source summaries for the requested page."""
        where = ""
        parameters: tuple[object, ...] = ()
        if lottery_type is not None:
            where = "WHERE json_extract(manifest_json, '$.lottery_type')=? "
            parameters = (lottery_type,)
        with self._connect() as connection:
            run_rows = connection.execute(
                "SELECT run_id,json_extract(manifest_json,'$.run_id'),"
                "json_extract(manifest_json,'$.lottery_type'),"
                "json_extract(manifest_json,'$.execution_version'),"
                "json_extract(manifest_json,'$.dataset_identity'),"
                "json_extract(manifest_json,'$.source_identity'),"
                "json_extract(manifest_json,'$.source_kind'),"
                "json_extract(manifest_json,'$.source_locator'),"
                "json_extract(manifest_json,'$.source_hash'),"
                "json_extract(manifest_json,'$.target_draw_count'),"
                "json_type(manifest_json,'$.target_draw_count'),"
                "json_extract(manifest_json,'$.status'),"
                "json_extract(manifest_json,'$.run_status'),"
                "json_extract(manifest_json,'$.status_counts'),"
                "expected_cells,created_at "
                "FROM replay_backfill_runs "
                + where
                + "ORDER BY created_at DESC,run_id LIMIT ? OFFSET ?",
                (*parameters, limit, offset),
            ).fetchall()
            run_ids = [str(row[0]) for row in run_rows]
            source_counts: dict[str, tuple[int, int]] = {}
            main_sources: dict[str, tuple[object, ...]] = {}
            if run_ids:
                placeholders = ",".join("?" for _ in run_ids)
                count_rows = connection.execute(
                    "SELECT run_id,COUNT(*),SUM(CASE WHEN source_kind='CAUSAL_HISTORY' "
                    "THEN 1 ELSE 0 END) FROM replay_backfill_sources WHERE run_id IN ("
                    + placeholders
                    + ") GROUP BY run_id",
                    run_ids,
                ).fetchall()
                source_counts = {
                    str(run_id): (int(count), int(causal_count or 0))
                    for run_id, count, causal_count in count_rows
                }
                for run_id in run_ids:
                    count, causal_count = source_counts.get(run_id, (0, 0))
                    if count == 0 or (count > 1 and causal_count == 0):
                        continue
                    source_filter = "" if count == 1 else " AND source_kind!='CAUSAL_HISTORY'"
                    source_row = connection.execute(
                        "SELECT source_identity,source_kind,source_locator,source_hash,"
                        "artifact_only "
                        "FROM replay_backfill_sources WHERE run_id=?"
                        + source_filter
                        + " ORDER BY source_identity LIMIT 1",
                        (run_id,),
                    ).fetchone()
                    if source_row is not None:
                        main_sources[run_id] = tuple(source_row)

        items: list[JsonObject] = []
        for row in run_rows:
            (
                run_id,
                manifest_run_id,
                lottery_type_value,
                execution_version,
                dataset_identity,
                manifest_source_identity,
                manifest_source_kind,
                manifest_source_locator,
                manifest_source_hash,
                raw_target_count,
                raw_target_count_type,
                raw_status,
                raw_run_status,
                raw_status_counts,
                expected_cells,
                created_at,
            ) = row
            if manifest_run_id not in (None, run_id):
                raise ValueError("run manifest identity does not match stored run")
            source_count, causal_count = source_counts.get(str(run_id), (0, 0))
            chosen = main_sources.get(str(run_id))
            main_source: JsonObject | None = None
            if chosen is not None:
                main_source = {
                    "source_identity": chosen[0],
                    "source_kind": chosen[1],
                    "source_locator": chosen[2],
                    "source_hash": chosen[3],
                    "artifact_only": bool(chosen[4]),
                }
            status = (
                raw_status
                if isinstance(raw_status, str) and raw_status.strip()
                else raw_run_status
            )
            status_counts_value: object = None
            if isinstance(raw_status_counts, str):
                try:
                    status_counts_value = json.loads(raw_status_counts)
                except json.JSONDecodeError:
                    status_counts_value = None
            items.append(
                {
                    "run_id": run_id,
                    "lottery_type": lottery_type_value,
                    "created_at": created_at,
                    "execution_version": execution_version,
                    "dataset_identity": dataset_identity,
                    "source_identity": (
                        main_source.get("source_identity")
                        if main_source is not None
                        else manifest_source_identity
                    ),
                    "source_kind": (
                        main_source.get("source_kind")
                        if main_source is not None
                        else manifest_source_kind
                    ),
                    "source_locator": (
                        main_source.get("source_locator")
                        if main_source is not None
                        else manifest_source_locator
                    ),
                    "source_hash": (
                        main_source.get("source_hash")
                        if main_source is not None
                        else manifest_source_hash
                    ),
                    "source_count": source_count,
                    "main_source": main_source,
                    "target_draw_count": (
                        raw_target_count
                        if raw_target_count_type == "integer"
                        and type(raw_target_count) is int
                        and raw_target_count >= 0
                        else None
                    ),
                    "expected_cell_count": expected_cells,
                    "status": status if isinstance(status, str) and status.strip() else "UNKNOWN",
                    "status_counts": (
                        status_counts_value if isinstance(status_counts_value, dict) else None
                    ),
                }
            )
        return items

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
