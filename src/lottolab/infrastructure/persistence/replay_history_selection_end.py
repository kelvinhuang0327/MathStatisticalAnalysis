"""Replay history queries constrained to each lottery's selection end."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any, cast

import lottolab.infrastructure.persistence.replay_backfill_store as replay_backfill_store
from lottolab.application.holdout.promotion import DrawReadMode, selection_upper_bound
from lottolab.domain.historical_replay import (
    SourceHistoryProvenanceStatus,
    parse_source_history_provenance_status,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    JsonObject,
    SQLiteBackfillStore,
)


def _history_portfolio_context(
    manifest: JsonObject,
    payload: JsonObject,
    run_id: str,
    lottery_type: str,
    *,
    stored_identity: JsonObject,
) -> JsonObject:
    """Keep the shared persisted-payload validation identical to the base store."""
    context_builder = getattr(replay_backfill_store, "_research_portfolio_context", None)
    if not callable(context_builder):
        raise TypeError("replay portfolio context builder is unavailable")
    return cast(Callable[..., JsonObject], context_builder)(
        manifest,
        payload,
        run_id,
        lottery_type,
        stored_identity=stored_identity,
    )


class ReplayHistoryPageStore(SQLiteBackfillStore):
    """Limit scoped targets before applying recent-period selection."""

    def __init__(
        self,
        database: Path,
        *,
        read_only: bool = False,
        immutable_read_only: bool = False,
        immutable_lock_identity: tuple[int, int] | None = None,
        ranking_read_mode: DrawReadMode = DrawReadMode.STANDARD,
    ) -> None:
        super().__init__(
            database,
            read_only=read_only,
            immutable_read_only=immutable_read_only,
            immutable_lock_identity=immutable_lock_identity,
            ranking_read_mode=ranking_read_mode,
        )
        self._run_listing_lock = threading.Lock()
        self._run_listing_signature: tuple[tuple[int, int, int, int, int] | None, ...] | None = None
        self._run_listing_indices: dict[str | None, list[tuple[str, str]]] | None = None
        self._latest_run_has_reference_projection: dict[str, bool] = {}

    def _run_listing_file_signature(
        self,
    ) -> tuple[tuple[int, int, int, int, int] | None, ...] | None:
        signature: list[tuple[int, int, int, int, int] | None] = []
        for path in (
            self.database,
            Path(f"{self.database}-wal"),
            Path(f"{self.database}-journal"),
        ):
            try:
                metadata = path.stat()
            except FileNotFoundError:
                if path == self.database:
                    return None
                signature.append(None)
                continue
            except OSError:
                return None
            signature.append(
                (
                    metadata.st_dev,
                    metadata.st_ino,
                    metadata.st_size,
                    metadata.st_mtime_ns,
                    metadata.st_ctime_ns,
                )
            )
        return tuple(signature)

    @staticmethod
    def _sort_run_index(rows: list[tuple[str, str]]) -> list[tuple[str, str]]:
        rows.sort(key=lambda item: item[0])
        rows.sort(key=lambda item: item[1], reverse=True)
        return rows

    def _load_run_listing_indices(self) -> dict[str | None, list[tuple[str, str]]]:
        with self._connect() as connection:
            connection.execute("BEGIN")
            raw_runs = connection.execute(
                "SELECT run_id,created_at FROM replay_backfill_runs"
            ).fetchall()
            raw_inventory = connection.execute(
                "SELECT DISTINCT run_id,lottery_type FROM replay_backfill_strategy_inventory"
            ).fetchall()
            inventory_types: dict[str, set[str]] = {}
            for raw_run_id, raw_lottery_type in raw_inventory:
                if isinstance(raw_run_id, str) and isinstance(raw_lottery_type, str):
                    inventory_types.setdefault(raw_run_id, set()).add(raw_lottery_type)

            run_rows = [(str(run_id), str(created_at)) for run_id, created_at in raw_runs]
            unresolved_ids = [
                run_id
                for run_id, _created_at in run_rows
                if len(inventory_types.get(run_id, set())) != 1
            ]
            manifest_lotteries: dict[str, str] = {}
            for start in range(0, len(unresolved_ids), 200):
                chunk = unresolved_ids[start : start + 200]
                if not chunk:
                    continue
                placeholders = ",".join("?" for _ in chunk)
                manifest_rows = connection.execute(
                    "SELECT run_id,manifest_json FROM replay_backfill_runs WHERE run_id IN ("
                    + placeholders
                    + ")",
                    chunk,
                ).fetchall()
                for raw_run_id, raw_manifest in manifest_rows:
                    if not isinstance(raw_run_id, str) or not isinstance(raw_manifest, str):
                        continue
                    manifest_value: object = json.loads(raw_manifest)
                    if type(manifest_value) is dict:
                        raw_lottery_type = cast(dict[str, object], manifest_value).get(
                            "lottery_type"
                        )
                        if isinstance(raw_lottery_type, str):
                            manifest_lotteries[raw_run_id] = raw_lottery_type

        all_rows = self._sort_run_index(run_rows)
        by_lottery: dict[str | None, list[tuple[str, str]]] = {None: all_rows}
        supported_lotteries = {"BIG_LOTTO", "DAILY_539", "POWER_LOTTO"}
        for lottery_type in supported_lotteries:
            rows: list[tuple[str, str]] = []
            for run_id, created_at in run_rows:
                types = inventory_types.get(run_id, set())
                resolved_lottery = (
                    next(iter(types))
                    if len(types) == 1
                    else manifest_lotteries.get(run_id)
                )
                if resolved_lottery == lottery_type:
                    rows.append((run_id, created_at))
            by_lottery[lottery_type] = self._sort_run_index(rows)
        return by_lottery

    def _ensure_run_listing_indices(self) -> bool:
        signature = self._run_listing_file_signature()
        if signature is None:
            return False
        if signature == self._run_listing_signature and self._run_listing_indices is not None:
            return True
        with self._run_listing_lock:
            signature = self._run_listing_file_signature()
            if signature is None:
                return False
            if signature == self._run_listing_signature and self._run_listing_indices is not None:
                return True
            try:
                indices = self._load_run_listing_indices()
            except (OSError, sqlite3.Error, ValueError, TypeError):
                return False
            if self._run_listing_file_signature() != signature:
                return False
            self._run_listing_indices = indices
            self._run_listing_signature = signature
            self._latest_run_has_reference_projection.clear()
            return True

    def warm_run_listing_cache(self) -> bool:
        """Prepare the small run-order index before the history page is requested."""
        return self._ensure_run_listing_indices()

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
        if self._ensure_run_listing_indices():
            indices = self._run_listing_indices
            if indices is None:
                return None
            for run_id, _created_at in indices.get(lottery_type, []):
                with self._run_listing_lock:
                    has_projection = self._latest_run_has_reference_projection.get(run_id)
                if has_projection is None:
                    try:
                        with self._connect() as connection:
                            row = connection.execute(
                                "SELECT json_type(manifest_json,'$.reference_projection') "
                                "FROM replay_backfill_runs WHERE run_id=?",
                                (run_id,),
                            ).fetchone()
                    except (sqlite3.Error, ValueError):
                        break
                    if row is None:
                        break
                    has_projection = row[0] is not None
                    with self._run_listing_lock:
                        self._latest_run_has_reference_projection[run_id] = has_projection
                if not has_projection:
                    return run_id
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
        if self._ensure_run_listing_indices():
            indices = self._run_listing_indices
            return [] if indices is None else list(indices.get(lottery_type, []))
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
        if self._ensure_run_listing_indices():
            indices = self._run_listing_indices
            if indices is None:
                return []
            page_rows = indices.get(lottery_type, [])[offset : offset + limit]
            page_ids = [run_id for run_id, _created_at in page_rows]
            if not page_ids:
                return []
            placeholders = ",".join("?" for _ in page_ids)
            with self._connect() as connection:
                raw_rows = connection.execute(
                    "SELECT run_id,manifest_json,expected_cells,created_at "
                    "FROM replay_backfill_runs WHERE run_id IN ("
                    + placeholders
                    + ")",
                    page_ids,
                ).fetchall()
                source_count_rows = connection.execute(
                    "SELECT run_id,COUNT(*),SUM(CASE WHEN source_kind='CAUSAL_HISTORY' "
                    "THEN 1 ELSE 0 END) FROM replay_backfill_sources WHERE run_id IN ("
                    + placeholders
                    + ") GROUP BY run_id",
                    page_ids,
                ).fetchall()
                source_counts = {
                    str(run_id): (int(count), int(causal_count or 0))
                    for run_id, count, causal_count in source_count_rows
                }
                single_source_ids = [
                    run_id for run_id in page_ids if source_counts.get(run_id, (0, 0))[0] == 1
                ]
                multi_source_ids = [
                    run_id
                    for run_id in page_ids
                    if source_counts.get(run_id, (0, 0))[0] > 1
                    and source_counts.get(run_id, (0, 0))[1] > 0
                ]
                chosen_sources: dict[str, tuple[object, ...]] = {}
                if single_source_ids:
                    single_placeholders = ",".join("?" for _ in single_source_ids)
                    single_rows = connection.execute(
                        "SELECT run_id,source_identity,source_kind,source_locator,source_hash,"
                        "artifact_only FROM replay_backfill_sources WHERE run_id IN ("
                        + single_placeholders
                        + ") ORDER BY run_id,source_identity",
                        single_source_ids,
                    ).fetchall()
                    chosen_sources.update({str(row[0]): tuple(row) for row in single_rows})
                if multi_source_ids:
                    multi_placeholders = ",".join("?" for _ in multi_source_ids)
                    multi_rows = connection.execute(
                        "SELECT source.run_id,source.source_identity,source.source_kind,"
                        "source.source_locator,source.source_hash,source.artifact_only "
                        "FROM replay_backfill_sources AS source JOIN ("
                        "SELECT run_id,MIN(source_identity) AS source_identity "
                        "FROM replay_backfill_sources WHERE run_id IN ("
                        + multi_placeholders
                        + ") AND source_kind!='CAUSAL_HISTORY' GROUP BY run_id"
                        ") AS selected USING(run_id,source_identity)",
                        multi_source_ids,
                    ).fetchall()
                    chosen_sources.update({str(row[0]): tuple(row) for row in multi_rows})
            rows_by_id: dict[str, tuple[object, ...]] = {
                str(row[0]): tuple(row) for row in raw_rows
            }
            if any(run_id not in rows_by_id for run_id in page_ids):
                raise ValueError("run listing snapshot changed")

            items: list[JsonObject] = []
            for run_id in page_ids:
                raw_row = rows_by_id[run_id]
                manifest_value: object = json.loads(cast(str, raw_row[1]))
                if not isinstance(manifest_value, dict):
                    raise ValueError("run manifest is invalid")
                manifest = cast(JsonObject, manifest_value)
                if manifest.get("run_id") not in (None, run_id):
                    raise ValueError("run manifest identity does not match stored run")
                source_count, causal_count = source_counts.get(run_id, (0, 0))
                chosen = chosen_sources.get(run_id)
                main_source: JsonObject | None = None
                if chosen is not None:
                    main_source = {
                        "source_identity": chosen[1],
                        "source_kind": chosen[2],
                        "source_locator": chosen[3],
                        "source_hash": chosen[4],
                        "artifact_only": bool(chosen[5]),
                    }
                raw_status = manifest.get("status")
                raw_run_status = manifest.get("run_status")
                status = (
                    raw_status
                    if isinstance(raw_status, str) and raw_status.strip()
                    else raw_run_status
                )
                raw_status_counts = manifest.get("status_counts")
                raw_target_count = manifest.get("target_draw_count")
                items.append(
                    {
                        "run_id": run_id,
                        "lottery_type": manifest.get("lottery_type"),
                        "created_at": raw_row[3],
                        "execution_version": manifest.get("execution_version"),
                        "dataset_identity": manifest.get("dataset_identity"),
                        "source_identity": (
                            main_source.get("source_identity")
                            if main_source is not None
                            else manifest.get("source_identity")
                        ),
                        "source_kind": (
                            main_source.get("source_kind")
                            if main_source is not None
                            else manifest.get("source_kind")
                        ),
                        "source_locator": (
                            main_source.get("source_locator")
                            if main_source is not None
                            else manifest.get("source_locator")
                        ),
                        "source_hash": (
                            main_source.get("source_hash")
                            if main_source is not None
                            else manifest.get("source_hash")
                        ),
                        "source_count": source_count,
                        "main_source": main_source,
                        "target_draw_count": (
                            raw_target_count
                            if type(raw_target_count) is int and raw_target_count >= 0
                            else None
                        ),
                        "expected_cell_count": raw_row[2],
                        "status": (
                            status if isinstance(status, str) and status.strip() else "UNKNOWN"
                        ),
                        "status_counts": (
                            raw_status_counts if isinstance(raw_status_counts, dict) else None
                        ),
                    }
                )
            return items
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

    def prediction_page(
        self,
        *,
        lottery_type: str,
        run_id: str | None = None,
        strategy_id: str | None,
        strategy_version: str | None = None,
        from_date: str | None,
        to_date: str | None,
        period: int | None,
        limit: int,
        after: tuple[str, int, str, str, str] | None = None,
    ) -> JsonObject:
        """Apply the history-only inventory filter without changing persisted identity."""
        if limit < 1 or limit > 250:
            raise ValueError("limit must be between 1 and 250")
        if period not in {None, 50, 300, 750}:
            raise ValueError("period must be 50, 300, 750, or ALL")
        if strategy_version is not None:
            if strategy_id is None:
                raise ValueError("strategy_version requires strategy_id")
            if not strategy_version or strategy_version != strategy_version.strip():
                raise ValueError("strategy_version must be a non-blank exact value")
        if from_date is not None:
            date.fromisoformat(from_date)
        if to_date is not None:
            date.fromisoformat(to_date)
        if from_date and to_date and from_date > to_date:
            raise ValueError("invalid date range")
        selected_run_id = run_id or self.latest_run_id(lottery_type)
        if selected_run_id is None:
            return {"run_id": None, "total_count": 0, "items": []}
        manifest = self.run_manifest(selected_run_id)
        if manifest.get("lottery_type") != lottery_type:
            raise ValueError("run lottery type does not match query")
        target_ids = self._scope_target_ids(
            selected_run_id,
            lottery_type,
            manifest,
            from_date=from_date,
            to_date=to_date,
            period=period,
        )
        if not target_ids:
            return {"run_id": selected_run_id, "total_count": 0, "items": []}

        clauses = ["r.run_id=?", "c.lottery_type=?"]
        params: list[Any] = [selected_run_id, lottery_type]
        if len(target_ids) <= 700:
            target_placeholders = ",".join("?" for _ in target_ids)
            clauses.append(f"c.target_draw_id IN ({target_placeholders})")
            params.extend(target_ids)
        else:
            clauses.append("c.target_draw_id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(target_ids, separators=(",", ":")))
        if strategy_id is not None:
            clauses.append("c.strategy_id=?")
            params.append(strategy_id)
        else:
            raw_strategies = manifest.get("strategies")
            if type(raw_strategies) is list:
                strategy_ids: list[str] = []
                seen_strategy_ids: set[str] = set()
                valid_inventory = True
                for raw_strategy in cast(list[object], raw_strategies):
                    if type(raw_strategy) is not dict:
                        valid_inventory = False
                        break
                    strategy = cast(dict[str, object], raw_strategy)
                    raw_strategy_id = strategy.get("strategy_id")
                    if type(raw_strategy_id) is not str or not raw_strategy_id:
                        valid_inventory = False
                        break
                    if raw_strategy_id not in seen_strategy_ids:
                        seen_strategy_ids.add(raw_strategy_id)
                        strategy_ids.append(raw_strategy_id)
                if valid_inventory and strategy_ids:
                    cursor_parameter_count = 15 if after is not None else 0
                    remaining_strategy_parameters = (
                        999 - len(params) - cursor_parameter_count - 1
                    )
                    if len(strategy_ids) <= remaining_strategy_parameters:
                        strategy_placeholders = ",".join("?" for _ in strategy_ids)
                        clauses.append(f"c.strategy_id IN ({strategy_placeholders})")
                        params.extend(strategy_ids)
                    else:
                        clauses.append("c.strategy_id IN (SELECT value FROM json_each(?))")
                        params.append(json.dumps(strategy_ids, separators=(",", ":")))
        if strategy_version is not None:
            clauses.append("c.strategy_version=?")
            params.append(strategy_version)
        where = " AND ".join(clauses)
        with self._connect() as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM replay_backfill_cells c JOIN replay_backfill_run_cells r "
                f"USING(cell_identity) WHERE {where}",
                params,
            ).fetchone()[0]
            page_clauses = list(clauses)
            page_params = list(params)
            if after is not None:
                page_clauses.append(
                    "(c.target_draw_date>? OR (c.target_draw_date=? AND "
                    "CAST(c.target_draw_id AS INTEGER)>?) OR (c.target_draw_date=? AND "
                    "CAST(c.target_draw_id AS INTEGER)=? AND c.strategy_id>?) OR "
                    "(c.target_draw_date=? AND CAST(c.target_draw_id AS INTEGER)=? AND "
                    "c.strategy_id=? AND c.strategy_version>?) OR "
                    "(c.target_draw_date=? AND CAST(c.target_draw_id AS INTEGER)=? AND "
                    "c.strategy_id=? AND c.strategy_version=? AND c.cell_identity>?))"
                )
                draw_date, draw_id, sid, version, cell_id = after
                page_params.extend(
                    [
                        draw_date,
                        draw_date,
                        draw_id,
                        draw_date,
                        draw_id,
                        sid,
                        draw_date,
                        draw_id,
                        sid,
                        version,
                        draw_date,
                        draw_id,
                        sid,
                        version,
                        cell_id,
                    ]
                )
            page_where = " AND ".join(page_clauses)
            rows = connection.execute(
                "SELECT c.payload_json,c.target_draw_date,c.target_draw_id,c.strategy_id,"
                "c.strategy_version,c.cell_identity,c.lottery_type,c.dataset_identity,"
                "c.execution_version,c.result_identity FROM replay_backfill_cells c "
                "JOIN replay_backfill_run_cells r USING(cell_identity) "
                f"WHERE {page_where} ORDER BY c.target_draw_date,CAST(c.target_draw_id AS INTEGER),"
                "c.strategy_id,c.strategy_version,c.cell_identity LIMIT ?",
                (*page_params, limit + 1),
            ).fetchall()
            output_rows: list[JsonObject] = []
            for row in rows:
                payload = json.loads(row[0])
                source_row = connection.execute(
                    "SELECT source_identity,source_kind,source_locator,source_hash,artifact_only "
                    "FROM replay_backfill_sources WHERE run_id=? AND source_identity=?",
                    (selected_run_id, f"causal-history:{row[5]}"),
                ).fetchone()
                cutoff_source = (
                    None
                    if source_row is None
                    else {
                        "source_identity": source_row[0],
                        "source_kind": source_row[1],
                        "source_locator": source_row[2],
                        "source_hash": source_row[3],
                        "artifact_only": bool(source_row[4]),
                    }
                )
                stored_identity: JsonObject = {
                    "target_draw_date": row[1],
                    "target_draw_id": row[2],
                    "strategy_id": row[3],
                    "strategy_version": row[4],
                    "cell_identity": row[5],
                    "dataset_identity": row[7],
                    "execution_version": row[8],
                    "result_identity": row[9],
                }
                output_rows.append(
                    {
                        "payload": payload,
                        "identity": {
                            "lottery_type": row[6],
                            "run_id": selected_run_id,
                            "target_draw_id": row[2],
                            "target_draw_date": row[1],
                            "strategy_id": row[3],
                            "strategy_version": row[4],
                            "cell_identity": row[5],
                            "dataset_identity": row[7],
                            "execution_version": row[8],
                            "result_identity": row[9],
                        },
                        "cutoff_source": cutoff_source,
                        "portfolio_context": _history_portfolio_context(
                            manifest,
                            payload,
                            selected_run_id,
                            lottery_type,
                            stored_identity=stored_identity,
                        ),
                        "key": [row[1], int(row[2]), row[3], row[4], row[5]],
                    }
                )
        return {
            "run_id": selected_run_id,
            "total_count": total,
            "rows": output_rows,
        }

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
