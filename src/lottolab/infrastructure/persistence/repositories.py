"""Operation-scoped SQLite repositories for draw data and ingestion history."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from typing import Never, cast

from lottolab.application.draw_automation import IngestionAuditContext
from lottolab.application.draw_data import (
    MAX_INGESTION_ITEM_DETAILS,
    DrawHistoryPage,
    DrawHistoryQuery,
    DrawRecord,
    ExistingDrawConflictError,
    ImportCommitResult,
    IngestionItemRecord,
    IngestionRunDetail,
    IngestionRunPage,
    IngestionRunQuery,
    IngestionRunRecord,
    InvalidDrawImportError,
    RepositoryBusyError,
    RepositoryUnavailableError,
)
from lottolab.application.holdout.promotion import (
    DrawReadMode,
    draw_excluded_ids,
    draw_upper_bound,
    load_boundaries,
    visible_history,
)
from lottolab.application.use_cases.batch_draw_imports import BATCH_PARSER_VERSION
from lottolab.domain.batch_imports import (
    BatchDrawImportCommit,
    BatchDrawImportPreview,
    ImportFileResult,
    ImportFileStatus,
    ImportIssue,
    summarize_import_files,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.ingestion import (
    DrawCsvParseResult,
    IngestionItemDisposition,
    IngestionOperationType,
    IngestionRunStatus,
    NormalizedDrawInput,
)
from lottolab.infrastructure.persistence.draw_schema import (
    LocalDataError,
    LocalDataPaths,
    SchemaMigrationError,
    initialize_schema,
    open_database,
    verify_schema_read_only,
)

_DRAW_COLUMNS = """
    id, lottery_type, draw_number, draw_date, main_numbers_json,
    special_numbers_json, normalized_record_hash, source_name,
    source_reference, ingestion_run_id, created_at, updated_at
"""
_RUN_COLUMNS = """
    r.id, r.operation_type, r.status, r.lottery_type, r.source_filename,
    r.source_sha256, r.parser_version, c.provider, c.provider_version,
    c.requested_start, c.requested_end, c.resolved_start, c.resolved_end,
    COALESCE(c.fetched_count, r.total_count), r.total_count, r.inserted_count,
    r.skipped_count, r.conflict_count, r.failed_count, r.first_draw_number,
    r.last_draw_number, r.started_at, r.completed_at, r.error_summary
"""
_RUN_COLUMNS_V1 = """
    r.id, r.operation_type, r.status, r.lottery_type, r.source_filename,
    r.source_sha256, r.parser_version, NULL, NULL, NULL, NULL,
    r.first_draw_number, r.last_draw_number, r.total_count, r.total_count,
    r.inserted_count, r.skipped_count, r.conflict_count, r.failed_count,
    r.first_draw_number, r.last_draw_number, r.started_at, r.completed_at,
    r.error_summary
"""
MAX_BATCH_COMMIT_ROWS = 500


class _StoredDataError(RuntimeError):
    """A database value cannot be represented by the application read model."""


@dataclass(frozen=True, slots=True)
class _ImportDecision:
    row: NormalizedDrawInput
    disposition: IngestionItemDisposition


@dataclass(frozen=True, slots=True)
class _BatchRow:
    file_index: int
    row: NormalizedDrawInput


@dataclass(frozen=True, slots=True)
class _BatchChunkOutcome:
    result: ImportCommitResult
    decisions: tuple[_ImportDecision, ...]


class SQLiteDrawRepository:
    """Draw-table operations bound to one caller-owned connection."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        mode: DrawReadMode = DrawReadMode.EXPERIMENT,
    ) -> None:
        self._connection = connection
        self._mode = DrawReadMode(mode)

    def find(self, lottery_type: LotteryType, draw_number: str) -> DrawRecord | None:
        upper_bound = draw_upper_bound(lottery_type.value, self._mode)
        excluded_ids = draw_excluded_ids(lottery_type.value, self._mode)
        bound_clause = "" if upper_bound is None else " AND CAST(draw_number AS INTEGER) <= ?"
        excluded_clause = (
            ""
            if not excluded_ids
            else " AND CAST(draw_number AS INTEGER) NOT IN ("
            + ",".join("?" for _ in excluded_ids)
            + ")"
        )
        parameters: tuple[object, ...] = (lottery_type.value, draw_number)
        if upper_bound is not None:
            parameters = (*parameters, upper_bound)
        parameters = (*parameters, *(int(draw) for draw in excluded_ids))
        row = self._connection.execute(
            f"SELECT {_DRAW_COLUMNS} FROM draws WHERE lottery_type = ? AND draw_number = ?"
            f"{bound_clause}{excluded_clause}",
            parameters,
        ).fetchone()
        if row is None:
            return None
        record = _draw_record(row)
        visible_history(record.lottery_type.value, [record.draw_number], self._mode)
        return record

    def insert(
        self,
        row: NormalizedDrawInput,
        *,
        run_id: str,
        source_filename: str,
        timestamp: datetime,
    ) -> None:
        encoded_main = json.dumps(row.main_numbers, separators=(",", ":"))
        encoded_special = json.dumps(row.special_numbers, separators=(",", ":"))
        timestamp_text = _format_utc(timestamp)
        self._connection.execute(
            """
            INSERT INTO draws (
                lottery_type, draw_number, draw_date, main_numbers_json,
                special_numbers_json, normalized_record_hash, source_name,
                source_reference, ingestion_run_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row.lottery_type.value,
                row.draw_number,
                row.draw_date.isoformat(),
                encoded_main,
                encoded_special,
                row.normalized_record_hash,
                row.source_name or source_filename,
                row.source,
                run_id,
                timestamp_text,
                timestamp_text,
            ),
        )

    def count(self, query: DrawHistoryQuery) -> int:
        where_sql, parameters = self._filters(query)
        row = self._connection.execute(
            f"SELECT COUNT(*) FROM draws{where_sql}", parameters
        ).fetchone()
        if row is None:
            raise _StoredDataError("draw count query returned no row")
        return _nonnegative_integer(row[0], "draw count")

    def query(self, query: DrawHistoryQuery) -> tuple[DrawRecord, ...]:
        where_sql, parameters = self._filters(query)
        offset = (query.page - 1) * query.page_size
        rows = self._connection.execute(
            f"""
            SELECT {_DRAW_COLUMNS}
            FROM draws{where_sql}
            ORDER BY draw_date DESC, draw_number DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            (*parameters, query.page_size, offset),
        ).fetchall()
        records = tuple(_draw_record(row) for row in rows)
        for lottery_type in {record.lottery_type for record in records}:
            visible_history(
                lottery_type.value,
                [record.draw_number for record in records if record.lottery_type is lottery_type],
                self._mode,
            )
        return records

    def _filters(self, query: DrawHistoryQuery) -> tuple[str, tuple[object, ...]]:
        where_sql, parameters = _draw_filters(query)
        if self._mode is DrawReadMode.STANDARD:
            if query.lottery_type is not None:
                excluded_ids = draw_excluded_ids(query.lottery_type.value, self._mode)
                clause = (
                    ""
                    if not excluded_ids
                    else "CAST(draw_number AS INTEGER) NOT IN ("
                    + ",".join("?" for _ in excluded_ids)
                    + ")"
                )
                mode_parameters = tuple(int(draw) for draw in excluded_ids)
            else:
                bounds = load_boundaries()
                clauses_by_lottery: list[str] = []
                values: list[object] = []
                for lottery in sorted(bounds):
                    excluded_ids = draw_excluded_ids(lottery, self._mode)
                    clauses_by_lottery.append(
                        "(lottery_type = ? AND CAST(draw_number AS INTEGER) NOT IN ("
                        + ",".join("?" for _ in excluded_ids)
                        + "))"
                    )
                    values.extend((lottery, *(int(draw) for draw in excluded_ids)))
                clause = "(" + " OR ".join(clauses_by_lottery) + ")"
                mode_parameters = tuple(values)
            separator = " AND " if where_sql else " WHERE "
            return f"{where_sql}{separator}{clause}", (*parameters, *mode_parameters)

        if query.lottery_type is not None:
            upper_bound = draw_upper_bound(query.lottery_type.value, self._mode)
            if upper_bound is None:  # pragma: no cover - bounded modes always have a ceiling
                raise _StoredDataError("bounded draw read mode has no upper bound")
            clause = "CAST(draw_number AS INTEGER) <= ?"
            mode_parameters: tuple[object, ...] = (upper_bound,)
        else:
            bounds = load_boundaries()
            clauses: list[str] = []
            mode_values: list[object] = []
            for lottery in sorted(bounds):
                upper_bound = draw_upper_bound(lottery, self._mode)
                if upper_bound is None:  # pragma: no cover - bounded modes always have a ceiling
                    raise _StoredDataError("bounded draw read mode has no upper bound")
                clauses.append("(lottery_type = ? AND CAST(draw_number AS INTEGER) <= ?)")
                mode_values.extend((lottery, upper_bound))
            clause = "(" + " OR ".join(clauses) + ")"
            mode_parameters = tuple(mode_values)

        separator = " AND " if where_sql else " WHERE "
        return f"{where_sql}{separator}{clause}", (*parameters, *mode_parameters)


class SQLiteIngestionRunRepository:
    """Ingestion-run operations bound to one caller-owned connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._has_context = (
            connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE type = 'table' "
                "AND name = 'ingestion_run_context'"
            ).fetchone()
            is not None
        )

    def create(
        self,
        *,
        run_id: str,
        lottery_type: LotteryType | None,
        result: DrawCsvParseResult,
        total_count: int,
        first_draw_number: str | None,
        last_draw_number: str | None,
        started_at: datetime,
        context: IngestionAuditContext | None = None,
    ) -> None:
        operation_type = (
            context.operation_type
            if context is not None
            else IngestionOperationType.DRAW_CSV_IMPORT
        )
        resolved_start = (
            context.resolved_start.isoformat()
            if context is not None and context.resolved_start is not None
            else first_draw_number
        )
        resolved_end = (
            context.resolved_end.isoformat()
            if context is not None and context.resolved_end is not None
            else last_draw_number
        )
        self._connection.execute(
            """
            INSERT INTO ingestion_runs (
                id, operation_type, status, lottery_type, source_filename,
                source_sha256, parser_version, total_count, inserted_count,
                skipped_count, conflict_count, failed_count, first_draw_number,
                last_draw_number, started_at, completed_at, error_summary
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, ?, ?, ?, NULL, NULL)
            """,
            (
                run_id,
                operation_type.value,
                IngestionRunStatus.RUNNING.value,
                lottery_type.value if lottery_type is not None else None,
                result.source_filename,
                result.content_sha256,
                result.parser_version,
                total_count,
                first_draw_number,
                last_draw_number,
                _format_utc(started_at),
            ),
        )
        if not self._has_context:
            raise _StoredDataError("current schema is missing ingestion run context")
        self._connection.execute(
            """
            INSERT INTO ingestion_run_context (
                ingestion_run_id, trigger, provider, provider_version,
                requested_start, requested_end, resolved_start, resolved_end,
                fetched_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                operation_type.value,
                None if context is None else context.provider_id,
                None if context is None else context.provider_version,
                None if context is None else context.requested_start.isoformat(),
                None if context is None else context.requested_end.isoformat(),
                resolved_start,
                resolved_end,
                total_count if context is None else context.fetched_count,
            ),
        )

    def complete(
        self,
        *,
        run_id: str,
        status: IngestionRunStatus,
        inserted_count: int,
        skipped_count: int,
        conflict_count: int,
        failed_count: int,
        completed_at: datetime,
        error_summary: str | None,
    ) -> None:
        if status not in (IngestionRunStatus.SUCCESS, IngestionRunStatus.FAILED):
            raise ValueError("an ingestion run can complete only as SUCCESS or FAILED")
        cursor = self._connection.execute(
            """
            UPDATE ingestion_runs
            SET status = ?, inserted_count = ?, skipped_count = ?,
                conflict_count = ?, failed_count = ?, completed_at = ?,
                error_summary = ?
            WHERE id = ? AND status = ? AND completed_at IS NULL
            """,
            (
                status.value,
                inserted_count,
                skipped_count,
                conflict_count,
                failed_count,
                _format_utc(completed_at),
                error_summary,
                run_id,
                IngestionRunStatus.RUNNING.value,
            ),
        )
        if cursor.rowcount != 1:
            raise _StoredDataError("ingestion run completion did not update exactly one row")

    def count(self, query: IngestionRunQuery) -> int:
        where_sql, parameters = _run_filters(query, has_context=self._has_context)
        context_join = (
            " LEFT JOIN ingestion_run_context c ON c.ingestion_run_id = r.id"
            if self._has_context
            else ""
        )
        row = self._connection.execute(
            "SELECT COUNT(*) FROM ingestion_runs r" + context_join + where_sql,
            parameters,
        ).fetchone()
        if row is None:
            raise _StoredDataError("ingestion run count query returned no row")
        return _nonnegative_integer(row[0], "ingestion run count")

    def query(self, query: IngestionRunQuery) -> tuple[IngestionRunRecord, ...]:
        where_sql, parameters = _run_filters(query, has_context=self._has_context)
        offset = (query.page - 1) * query.page_size
        columns = _RUN_COLUMNS if self._has_context else _RUN_COLUMNS_V1
        context_join = (
            "LEFT JOIN ingestion_run_context c ON c.ingestion_run_id = r.id"
            if self._has_context
            else ""
        )
        rows = self._connection.execute(
            f"""
            SELECT {columns}
            FROM ingestion_runs r
            {context_join}
            {where_sql}
            ORDER BY r.started_at DESC, r.id DESC
            LIMIT ? OFFSET ?
            """,
            (*parameters, query.page_size, offset),
        ).fetchall()
        return tuple(_ingestion_run_record(row) for row in rows)

    def get(self, run_id: str) -> IngestionRunRecord | None:
        columns = _RUN_COLUMNS if self._has_context else _RUN_COLUMNS_V1
        context_join = (
            "LEFT JOIN ingestion_run_context c ON c.ingestion_run_id = r.id"
            if self._has_context
            else ""
        )
        row = self._connection.execute(
            f"""
            SELECT {columns}
            FROM ingestion_runs r
            {context_join}
            WHERE r.id = ?
            """,
            (run_id,),
        ).fetchone()
        return None if row is None else _ingestion_run_record(row)


class SQLiteIngestionItemRepository:
    """Ingestion-item operations bound to one caller-owned connection."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def add(
        self,
        *,
        run_id: str,
        row: NormalizedDrawInput,
        disposition: IngestionItemDisposition,
        message: str,
    ) -> None:
        self._connection.execute(
            """
            INSERT INTO ingestion_items (
                ingestion_run_id, source_row_number, lottery_type, draw_number,
                disposition, normalized_record_hash, message
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                row.source_row_number,
                row.lottery_type.value,
                row.draw_number,
                disposition.value,
                row.normalized_record_hash,
                message,
            ),
        )

    def count_for_run(self, run_id: str) -> int:
        row = self._connection.execute(
            "SELECT COUNT(*) FROM ingestion_items WHERE ingestion_run_id = ?",
            (run_id,),
        ).fetchone()
        if row is None:
            raise _StoredDataError("ingestion item count query returned no row")
        return _nonnegative_integer(row[0], "ingestion item count")

    def list_for_run(
        self, run_id: str, *, limit: int = MAX_INGESTION_ITEM_DETAILS
    ) -> tuple[IngestionItemRecord, ...]:
        rows = self._connection.execute(
            """
            SELECT source_row_number, lottery_type, draw_number, disposition,
                   normalized_record_hash, message, NULL
            FROM ingestion_items
            WHERE ingestion_run_id = ?
            ORDER BY source_row_number, id
            LIMIT ?
            """,
            (run_id, limit),
        ).fetchall()
        return tuple(_ingestion_item_record(row) for row in rows)


class SQLiteDrawDataRepository:
    """Fresh-connection implementation of the application draw-data ports."""

    def __init__(
        self,
        paths: LocalDataPaths,
        *,
        mode: DrawReadMode = DrawReadMode.EXPERIMENT,
    ) -> None:
        self._paths = paths
        self._mode = DrawReadMode(mode)
        if self._mode is DrawReadMode.PROMOTION:
            raise ValueError("promotion mode is reserved for the promotion command")

    def list_draws(self, query: DrawHistoryQuery) -> DrawHistoryPage:
        try:
            if not verify_schema_read_only(self._paths):
                return DrawHistoryPage((), query.page, query.page_size, 0, 0)
            with open_database(self._paths, read_only=True) as connection:
                connection.execute("BEGIN")
                try:
                    repository = SQLiteDrawRepository(connection, mode=self._mode)
                    total_count = repository.count(query)
                    records = repository.query(query)
                finally:
                    if connection.in_transaction:
                        connection.rollback()
            return DrawHistoryPage(
                records=records,
                page=query.page,
                page_size=query.page_size,
                total_count=total_count,
                total_pages=_total_pages(total_count, query.page_size),
            )
        except (
            LocalDataError,
            SchemaMigrationError,
            sqlite3.DatabaseError,
            _StoredDataError,
        ) as exc:
            _raise_repository_error(exc)

    def get_draw(self, lottery_type: LotteryType, draw_number: str) -> DrawRecord | None:
        try:
            if not verify_schema_read_only(self._paths):
                return None
            with open_database(self._paths, read_only=True) as connection:
                return SQLiteDrawRepository(connection, mode=self._mode).find(
                    lottery_type, draw_number
                )
        except (
            LocalDataError,
            SchemaMigrationError,
            sqlite3.DatabaseError,
            _StoredDataError,
        ) as exc:
            _raise_repository_error(exc)

    def list_ingestion_runs(self, query: IngestionRunQuery) -> IngestionRunPage:
        try:
            if not verify_schema_read_only(self._paths):
                return IngestionRunPage((), query.page, query.page_size, 0, 0)
            with open_database(self._paths, read_only=True) as connection:
                connection.execute("BEGIN")
                try:
                    repository = SQLiteIngestionRunRepository(connection)
                    total_count = repository.count(query)
                    raw_records = repository.query(query)
                finally:
                    if connection.in_transaction:
                        connection.rollback()
            return IngestionRunPage(
                records=raw_records,
                page=query.page,
                page_size=query.page_size,
                total_count=total_count,
                total_pages=_total_pages(total_count, query.page_size),
            )
        except (
            LocalDataError,
            SchemaMigrationError,
            sqlite3.DatabaseError,
            _StoredDataError,
        ) as exc:
            _raise_repository_error(exc)

    def get_ingestion_run(self, run_id: str) -> IngestionRunDetail | None:
        try:
            if not verify_schema_read_only(self._paths):
                return None
            with open_database(self._paths, read_only=True) as connection:
                connection.execute("BEGIN")
                try:
                    run_repository = SQLiteIngestionRunRepository(connection)
                    raw_run = run_repository.get(run_id)
                    if raw_run is None:
                        return None
                    item_repository = SQLiteIngestionItemRepository(connection)
                    item_count = item_repository.count_for_run(run_id)
                    items = item_repository.list_for_run(run_id)
                finally:
                    if connection.in_transaction:
                        connection.rollback()
            return IngestionRunDetail(
                run=raw_run,
                items=items,
                item_count=item_count,
                items_truncated=item_count > len(items),
            )
        except (
            LocalDataError,
            SchemaMigrationError,
            sqlite3.DatabaseError,
            _StoredDataError,
        ) as exc:
            _raise_repository_error(exc)

    def apply_valid_import(self, result: DrawCsvParseResult) -> ImportCommitResult:
        if not result.is_valid:
            raise InvalidDrawImportError(result)

        try:
            initialize_schema(self._paths)
            with open_database(self._paths) as connection:
                return self._apply_transaction(connection, result=result, context=None)
        except (InvalidDrawImportError, ExistingDrawConflictError):
            raise
        except (
            LocalDataError,
            SchemaMigrationError,
            sqlite3.DatabaseError,
            _StoredDataError,
        ) as exc:
            _raise_repository_error(exc)

    def apply_valid_batch_import(self, preview: BatchDrawImportPreview) -> BatchDrawImportCommit:
        if not preview.is_valid:
            raise RepositoryUnavailableError("batch import preview is not valid")

        try:
            initialize_schema(self._paths)
            return self._apply_batch_chunks(preview=preview)
        except (
            LocalDataError,
            SchemaMigrationError,
            sqlite3.DatabaseError,
            _StoredDataError,
        ) as exc:
            _raise_repository_error(exc)

    def apply_automation_import(
        self,
        result: DrawCsvParseResult,
        context: IngestionAuditContext,
    ) -> ImportCommitResult:
        if not result.is_valid:
            raise InvalidDrawImportError(result)
        if context.fetched_count != len(result.normalized_rows):
            raise RepositoryUnavailableError("Provider audit counts are inconsistent")
        try:
            initialize_schema(self._paths)
            with open_database(self._paths) as connection:
                return self._apply_transaction(connection, result=result, context=context)
        except (InvalidDrawImportError, ExistingDrawConflictError):
            raise
        except (
            LocalDataError,
            SchemaMigrationError,
            sqlite3.DatabaseError,
            _StoredDataError,
        ) as exc:
            _raise_repository_error(exc)

    def record_automation_failure(
        self,
        context: IngestionAuditContext,
        *,
        error_code: str,
    ) -> None:
        if error_code not in {
            "AUTOMATION_NOT_CONFIGURED",
            "PROVIDER_CONTRACT_INVALID",
            "PROVIDER_UNAVAILABLE",
        }:
            raise RepositoryUnavailableError("Automation audit error code is invalid")
        try:
            initialize_schema(self._paths)
            with open_database(self._paths) as connection:
                run_id = str(uuid.uuid4())
                started_at = _utc_now()
                request_identity = (
                    f"{context.operation_type.value}|{context.lottery_type.value}|"
                    f"{context.requested_start.isoformat()}|"
                    f"{context.requested_end.isoformat()}|{context.provider_id}|"
                    f"{context.provider_version}"
                )
                connection.execute("BEGIN IMMEDIATE")
                try:
                    connection.execute(
                        """
                        INSERT INTO ingestion_runs (
                            id, operation_type, status, lottery_type,
                            source_filename, source_sha256, parser_version,
                            total_count, inserted_count, skipped_count,
                            conflict_count, failed_count, first_draw_number,
                            last_draw_number, started_at, completed_at,
                            error_summary
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, NULL,
                                  NULL, ?, ?, ?)
                        """,
                        (
                            run_id,
                            context.operation_type.value,
                            IngestionRunStatus.FAILED.value,
                            context.lottery_type.value,
                            context.provider_id,
                            hashlib.sha256(request_identity.encode("utf-8")).hexdigest(),
                            "AUTOMATION_AUDIT_V1",
                            context.fetched_count,
                            context.fetched_count,
                            _format_utc(started_at),
                            _format_utc(started_at),
                            error_code,
                        ),
                    )
                    connection.execute(
                        """
                        INSERT INTO ingestion_run_context (
                            ingestion_run_id, trigger, provider,
                            provider_version, requested_start, requested_end,
                            resolved_start, resolved_end, fetched_count
                        ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?)
                        """,
                        (
                            run_id,
                            context.operation_type.value,
                            context.provider_id,
                            context.provider_version,
                            context.requested_start.isoformat(),
                            context.requested_end.isoformat(),
                            context.fetched_count,
                        ),
                    )
                    connection.commit()
                except BaseException:
                    if connection.in_transaction:
                        connection.rollback()
                    raise
        except (
            LocalDataError,
            SchemaMigrationError,
            sqlite3.DatabaseError,
            _StoredDataError,
        ) as exc:
            _raise_repository_error(exc)

    def _apply_transaction(
        self,
        connection: sqlite3.Connection,
        *,
        result: DrawCsvParseResult,
        context: IngestionAuditContext | None,
    ) -> ImportCommitResult:
        rows = result.normalized_rows
        lottery_type = context.lottery_type if context is not None else _single_lottery_type(rows)
        first_draw_number = rows[0].draw_number if rows else None
        last_draw_number = rows[-1].draw_number if rows else None
        run_id = str(uuid.uuid4())
        started_at = _utc_now()
        draw_repository = SQLiteDrawRepository(connection, mode=DrawReadMode.STANDARD)
        run_repository = SQLiteIngestionRunRepository(connection)
        item_repository = SQLiteIngestionItemRepository(connection)

        connection.execute("BEGIN IMMEDIATE")
        try:
            run_repository.create(
                run_id=run_id,
                lottery_type=lottery_type,
                result=result,
                total_count=len(rows),
                first_draw_number=first_draw_number,
                last_draw_number=last_draw_number,
                started_at=started_at,
                context=context,
            )
            decisions = tuple(
                _classify(draw_repository.find(row.lottery_type, row.draw_number), row)
                for row in rows
            )
            if any(
                decision.disposition is IngestionItemDisposition.CONFLICT for decision in decisions
            ):
                connection.rollback()
                if context is None:
                    conflict_result = self._record_failed_conflict(
                        connection,
                        result=result,
                        run_id=run_id,
                        lottery_type=lottery_type,
                        first_draw_number=first_draw_number,
                        last_draw_number=last_draw_number,
                    )
                else:
                    conflict_result = self._record_failed_conflict(
                        connection,
                        result=result,
                        run_id=run_id,
                        lottery_type=lottery_type,
                        first_draw_number=first_draw_number,
                        last_draw_number=last_draw_number,
                        context=context,
                    )
                raise ExistingDrawConflictError(conflict_result)

            inserted_count = 0
            skipped_count = 0
            for decision in decisions:
                if decision.disposition is IngestionItemDisposition.INSERTED:
                    draw_repository.insert(
                        decision.row,
                        run_id=run_id,
                        source_filename=result.source_filename,
                        timestamp=started_at,
                    )
                    inserted_count += 1
                    message = "Inserted new draw."
                else:
                    skipped_count += 1
                    message = "Existing draw is semantically identical."
                item_repository.add(
                    run_id=run_id,
                    row=decision.row,
                    disposition=decision.disposition,
                    message=message,
                )

            completed_at = _utc_now()
            run_repository.complete(
                run_id=run_id,
                status=IngestionRunStatus.SUCCESS,
                inserted_count=inserted_count,
                skipped_count=skipped_count,
                conflict_count=0,
                failed_count=0,
                completed_at=completed_at,
                error_summary=None,
            )
            connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise

        committed = ImportCommitResult(
            run_id=run_id,
            status=IngestionRunStatus.SUCCESS,
            lottery_type=lottery_type,
            total_count=len(rows),
            inserted_count=inserted_count,
            skipped_count=skipped_count,
            conflict_count=0,
            failed_count=0,
            first_draw_number=first_draw_number,
            last_draw_number=last_draw_number,
            completed_at=completed_at,
        )
        if not committed.counts_are_consistent:
            raise _StoredDataError("successful ingestion counts are inconsistent")
        return committed

    def _apply_batch_chunks(self, *, preview: BatchDrawImportPreview) -> BatchDrawImportCommit:
        files = list(preview.files)
        batch_rows = self._validated_batch_rows(preview=preview, files=files)
        run_ids: list[str] = []
        committed_chunks = 0
        failed_chunks = 0

        for chunk_index, start in enumerate(range(0, len(batch_rows), MAX_BATCH_COMMIT_ROWS)):
            chunk = batch_rows[start : start + MAX_BATCH_COMMIT_ROWS]
            rows = tuple(item.row for item in chunk)
            try:
                outcome = self._apply_batch_chunk(
                    preview=preview,
                    chunk_index=chunk_index,
                    rows=rows,
                )
            except (
                LocalDataError,
                SchemaMigrationError,
                sqlite3.DatabaseError,
                _StoredDataError,
                RepositoryBusyError,
                RepositoryUnavailableError,
            ):
                failed_chunks += 1
                _mark_batch_chunk_failed(files, chunk)
                try:
                    failed = self._record_failed_batch_chunk(
                        preview=preview,
                        chunk_index=chunk_index,
                        rows=rows,
                    )
                except (
                    LocalDataError,
                    SchemaMigrationError,
                    sqlite3.DatabaseError,
                    _StoredDataError,
                    RepositoryBusyError,
                    RepositoryUnavailableError,
                ):
                    pass
                else:
                    if failed.run_id is not None:
                        run_ids.append(failed.run_id)
                continue

            committed_chunks += 1
            if outcome.result.run_id is not None:
                run_ids.append(outcome.result.run_id)
            for item, decision in zip(chunk, outcome.decisions, strict=True):
                _apply_batch_decision(files, item, decision)

        final_files = tuple(_finalize_batch_file(file) for file in files)
        summary = summarize_import_files(final_files)
        incomplete_rows = summary.conflict_rows + summary.failed_rows
        if incomplete_rows and summary.imported_rows:
            status = "PARTIAL_SUCCESS"
        elif incomplete_rows:
            status = "FAILED"
        else:
            status = "SUCCESS"
        error_parts: list[str] = []
        if failed_chunks:
            error_parts.append(f"{failed_chunks} persistence chunk(s) failed")
        if summary.conflict_rows:
            error_parts.append(f"{summary.conflict_rows} conflicting row(s) were rejected")
        if preview.summary.failed_rows:
            error_parts.append(f"{preview.summary.failed_rows} row(s) failed validation")
        completed_at = _utc_now()
        return BatchDrawImportCommit(
            run_id=run_ids[0] if run_ids else None,
            status=status,
            manifest_sha256=preview.manifest_sha256,
            summary=summary,
            files=final_files,
            completed_at=_format_utc(completed_at),
            error_summary="; ".join(error_parts) or None,
            run_ids=tuple(run_ids),
            committed_chunks=committed_chunks,
            failed_chunks=failed_chunks,
        )

    def _validated_batch_rows(
        self,
        *,
        preview: BatchDrawImportPreview,
        files: list[ImportFileResult],
    ) -> tuple[_BatchRow, ...]:
        if len(preview.row_file_indexes) != len(preview.normalized_rows):
            raise _StoredDataError("batch row provenance indexes are inconsistent")
        rows: list[_BatchRow] = []
        for file_index, row in zip(
            preview.row_file_indexes,
            preview.normalized_rows,
            strict=True,
        ):
            if not 0 <= file_index < len(files):
                raise _StoredDataError("batch row provenance index is invalid")
            rows.append(_BatchRow(file_index=file_index, row=row))
        return tuple(rows)

    def _apply_batch_chunk(
        self,
        *,
        preview: BatchDrawImportPreview,
        chunk_index: int,
        rows: tuple[NormalizedDrawInput, ...],
    ) -> _BatchChunkOutcome:
        if not 1 <= len(rows) <= MAX_BATCH_COMMIT_ROWS:
            raise _StoredDataError("batch chunk size is outside the 1..500 contract")
        run_id = str(uuid.uuid4())
        started_at = _utc_now()
        parse_result = _batch_chunk_parse_result(preview, chunk_index=chunk_index, rows=rows)
        first_draw_number = rows[0].draw_number
        last_draw_number = rows[-1].draw_number
        lottery_type = _batch_lottery_type(rows)
        with open_database(self._paths) as connection:
            draw_repository = SQLiteDrawRepository(connection, mode=DrawReadMode.STANDARD)
            run_repository = SQLiteIngestionRunRepository(connection)
            item_repository = SQLiteIngestionItemRepository(connection)
            connection.execute("BEGIN IMMEDIATE")
            try:
                run_repository.create(
                    run_id=run_id,
                    lottery_type=lottery_type,
                    result=parse_result,
                    total_count=len(rows),
                    first_draw_number=first_draw_number,
                    last_draw_number=last_draw_number,
                    started_at=started_at,
                    context=None,
                )
                decisions = tuple(
                    _classify(draw_repository.find(row.lottery_type, row.draw_number), row)
                    for row in rows
                )
                inserted_count = 0
                skipped_count = 0
                conflict_count = 0
                for decision in decisions:
                    if decision.disposition is IngestionItemDisposition.INSERTED:
                        draw_repository.insert(
                            decision.row,
                            run_id=run_id,
                            source_filename=parse_result.source_filename,
                            timestamp=started_at,
                        )
                        inserted_count += 1
                        message = "Inserted new draw."
                    elif decision.disposition is IngestionItemDisposition.SKIPPED_DUPLICATE:
                        skipped_count += 1
                        message = "Existing draw is semantically identical."
                    else:
                        conflict_count += 1
                        message = "Existing draw differs; row rejected without overwrite."
                    item_repository.add(
                        run_id=run_id,
                        row=decision.row,
                        disposition=decision.disposition,
                        message=message,
                    )
                completed_at = _utc_now()
                run_status = (
                    IngestionRunStatus.FAILED if conflict_count else IngestionRunStatus.SUCCESS
                )
                run_repository.complete(
                    run_id=run_id,
                    status=run_status,
                    inserted_count=inserted_count,
                    skipped_count=skipped_count,
                    conflict_count=conflict_count,
                    failed_count=0,
                    completed_at=completed_at,
                    error_summary=(
                        f"{conflict_count} conflicting row(s) rejected." if conflict_count else None
                    ),
                )
                connection.commit()
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise
        result = ImportCommitResult(
            run_id=run_id,
            status=run_status,
            lottery_type=lottery_type,
            total_count=len(rows),
            inserted_count=inserted_count,
            skipped_count=skipped_count,
            conflict_count=conflict_count,
            failed_count=0,
            first_draw_number=first_draw_number,
            last_draw_number=last_draw_number,
            completed_at=completed_at,
        )
        if not result.counts_are_consistent:
            raise _StoredDataError("batch chunk ingestion counts are inconsistent")
        return _BatchChunkOutcome(result=result, decisions=decisions)

    def _record_failed_batch_chunk(
        self,
        *,
        preview: BatchDrawImportPreview,
        chunk_index: int,
        rows: tuple[NormalizedDrawInput, ...],
    ) -> ImportCommitResult:
        run_id = str(uuid.uuid4())
        completed_at = _utc_now()
        parse_result = _batch_chunk_parse_result(preview, chunk_index=chunk_index, rows=rows)
        first_draw_number = rows[0].draw_number
        last_draw_number = rows[-1].draw_number
        lottery_type = _batch_lottery_type(rows)
        with open_database(self._paths) as connection:
            run_repository = SQLiteIngestionRunRepository(connection)
            item_repository = SQLiteIngestionItemRepository(connection)
            connection.execute("BEGIN IMMEDIATE")
            try:
                run_repository.create(
                    run_id=run_id,
                    lottery_type=lottery_type,
                    result=parse_result,
                    total_count=len(rows),
                    first_draw_number=first_draw_number,
                    last_draw_number=last_draw_number,
                    started_at=completed_at,
                    context=None,
                )
                for row in rows:
                    item_repository.add(
                        run_id=run_id,
                        row=row,
                        disposition=IngestionItemDisposition.FAILED,
                        message="Chunk failed before any candidate row was committed.",
                    )
                run_repository.complete(
                    run_id=run_id,
                    status=IngestionRunStatus.FAILED,
                    inserted_count=0,
                    skipped_count=0,
                    conflict_count=0,
                    failed_count=len(rows),
                    completed_at=completed_at,
                    error_summary="Batch chunk persistence failed.",
                )
                connection.commit()
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise
        return ImportCommitResult(
            run_id=run_id,
            status=IngestionRunStatus.FAILED,
            lottery_type=lottery_type,
            total_count=len(rows),
            inserted_count=0,
            skipped_count=0,
            conflict_count=0,
            failed_count=len(rows),
            first_draw_number=first_draw_number,
            last_draw_number=last_draw_number,
            completed_at=completed_at,
        )

    def _record_failed_conflict(
        self,
        connection: sqlite3.Connection,
        *,
        result: DrawCsvParseResult,
        run_id: str,
        lottery_type: LotteryType | None,
        first_draw_number: str | None,
        last_draw_number: str | None,
        context: IngestionAuditContext | None = None,
    ) -> ImportCommitResult:
        rows = result.normalized_rows
        draw_repository = SQLiteDrawRepository(connection, mode=DrawReadMode.STANDARD)
        connection.execute("BEGIN IMMEDIATE")
        try:
            decisions = tuple(
                _classify(draw_repository.find(row.lottery_type, row.draw_number), row)
                for row in rows
            )
            skipped_count = sum(
                decision.disposition is IngestionItemDisposition.SKIPPED_DUPLICATE
                for decision in decisions
            )
            conflict_count = sum(
                decision.disposition is IngestionItemDisposition.CONFLICT for decision in decisions
            )
            failed_count = len(rows) - skipped_count - conflict_count
            completed_at = _utc_now()

            run_repository = SQLiteIngestionRunRepository(connection)
            item_repository = SQLiteIngestionItemRepository(connection)
            run_repository.create(
                run_id=run_id,
                lottery_type=lottery_type,
                result=result,
                total_count=len(rows),
                first_draw_number=first_draw_number,
                last_draw_number=last_draw_number,
                started_at=completed_at,
                context=context,
            )
            for decision in decisions:
                disposition = decision.disposition
                if disposition is IngestionItemDisposition.INSERTED:
                    disposition = IngestionItemDisposition.FAILED
                    message = "Not inserted because the batch contains a conflict."
                elif disposition is IngestionItemDisposition.SKIPPED_DUPLICATE:
                    message = "Existing draw is semantically identical."
                else:
                    message = "Existing draw differs; batch rejected."
                item_repository.add(
                    run_id=run_id,
                    row=decision.row,
                    disposition=disposition,
                    message=message,
                )
            run_repository.complete(
                run_id=run_id,
                status=IngestionRunStatus.FAILED,
                inserted_count=0,
                skipped_count=skipped_count,
                conflict_count=conflict_count,
                failed_count=failed_count,
                completed_at=completed_at,
                error_summary="Batch rejected because existing draw data conflicts.",
            )
            connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise

        failed = ImportCommitResult(
            run_id=run_id,
            status=IngestionRunStatus.FAILED,
            lottery_type=lottery_type,
            total_count=len(rows),
            inserted_count=0,
            skipped_count=skipped_count,
            conflict_count=conflict_count,
            failed_count=failed_count,
            first_draw_number=first_draw_number,
            last_draw_number=last_draw_number,
            completed_at=completed_at,
        )
        if not failed.counts_are_consistent or failed.conflict_count < 1:
            raise _StoredDataError("failed ingestion counts are inconsistent")
        return failed


def _draw_filters(query: DrawHistoryQuery) -> tuple[str, tuple[object, ...]]:
    clauses: list[str] = []
    parameters: list[object] = []
    if query.lottery_type is not None:
        clauses.append("lottery_type = ?")
        parameters.append(query.lottery_type.value)
    if query.draw_number is not None:
        clauses.append("instr(draw_number, ?) > 0")
        parameters.append(query.draw_number)
    if query.date_from is not None:
        clauses.append("draw_date >= ?")
        parameters.append(query.date_from.isoformat())
    if query.date_to is not None:
        clauses.append("draw_date <= ?")
        parameters.append(query.date_to.isoformat())
    where_sql = " WHERE " + " AND ".join(clauses) if clauses else ""
    return where_sql, tuple(parameters)


def _run_filters(
    query: IngestionRunQuery,
    *,
    has_context: bool,
) -> tuple[str, tuple[object, ...]]:
    clauses: list[str] = []
    parameters: list[object] = []
    if query.status is not None:
        clauses.append("r.status = ?")
        parameters.append(query.status.value)
    if query.operation_type is not None:
        clauses.append("r.operation_type = ?")
        parameters.append(query.operation_type.value)
    if query.lottery_type is not None:
        clauses.append("r.lottery_type = ?")
        parameters.append(query.lottery_type.value)
    if query.source is not None:
        if has_context:
            clauses.append(
                "(instr(r.source_filename, ?) > 0 OR instr(COALESCE(c.provider, ''), ?) > 0)"
            )
            parameters.extend((query.source, query.source))
        else:
            clauses.append("instr(r.source_filename, ?) > 0")
            parameters.append(query.source)
    if query.date_from is not None:
        clauses.append("r.started_at >= ?")
        parameters.append(f"{query.date_from.isoformat()}T00:00:00Z")
    if query.date_to is not None:
        clauses.append("r.started_at < ?")
        parameters.append(
            f"{date.fromordinal(query.date_to.toordinal() + 1).isoformat()}T00:00:00Z"
        )
    where_sql = " WHERE " + " AND ".join(clauses) if clauses else ""
    return where_sql, tuple(parameters)


def _classify(existing: DrawRecord | None, row: NormalizedDrawInput) -> _ImportDecision:
    if existing is None:
        disposition = IngestionItemDisposition.INSERTED
    elif _semantically_equal(existing, row):
        disposition = IngestionItemDisposition.SKIPPED_DUPLICATE
    else:
        disposition = IngestionItemDisposition.CONFLICT
    return _ImportDecision(row=row, disposition=disposition)


def _semantically_equal(existing: DrawRecord, row: NormalizedDrawInput) -> bool:
    return (
        existing.normalized_record_hash == row.normalized_record_hash
        and existing.lottery_type is row.lottery_type
        and existing.draw_number == row.draw_number
        and existing.draw_date == row.draw_date
        and existing.main_numbers == row.main_numbers
        and existing.special_numbers == row.special_numbers
    )


def _single_lottery_type(rows: tuple[NormalizedDrawInput, ...]) -> LotteryType | None:
    lottery_types = {row.lottery_type for row in rows}
    if len(lottery_types) > 1:
        raise _StoredDataError("one ingestion run cannot mix lottery types")
    return next(iter(lottery_types), None)


def _batch_lottery_type(rows: tuple[NormalizedDrawInput, ...]) -> LotteryType | None:
    lottery_types = {row.lottery_type for row in rows}
    return next(iter(lottery_types)) if len(lottery_types) == 1 else None


def _batch_chunk_parse_result(
    preview: BatchDrawImportPreview,
    *,
    chunk_index: int,
    rows: tuple[NormalizedDrawInput, ...],
) -> DrawCsvParseResult:
    chunk_identity = hashlib.sha256(
        f"{preview.manifest_sha256}:{chunk_index}".encode("ascii")
    ).hexdigest()
    return DrawCsvParseResult(
        source_filename=f"{preview.source_filename}#chunk-{chunk_index + 1:04d}",
        content_sha256=chunk_identity,
        parser_version=BATCH_PARSER_VERSION,
        total_rows=len(rows),
        blank_rows=0,
        duplicate_input_rows=0,
        conflicting_input_rows=0,
        ignored_columns=(),
        normalized_rows=rows,
        errors=(),
    )


def _apply_batch_decision(
    files: list[ImportFileResult],
    item: _BatchRow,
    decision: _ImportDecision,
) -> None:
    current = files[item.file_index]
    if decision.disposition is IngestionItemDisposition.INSERTED:
        files[item.file_index] = replace(
            current,
            imported_rows=current.imported_rows + 1,
        )
        return
    accepted_rows = max(current.accepted_rows - 1, 0)
    if decision.disposition is IngestionItemDisposition.SKIPPED_DUPLICATE:
        code = "DUPLICATE_SKIPPED"
        message = "Identical draw already exists; row skipped safely."
        files[item.file_index] = replace(
            current,
            accepted_rows=accepted_rows,
            duplicate_rows=current.duplicate_rows + 1,
            issues=_issues_with_once(current.issues, code, message, item.row),
        )
        return
    code = "CONFLICT_REJECTED"
    message = "Existing draw differs; row rejected without overwrite."
    files[item.file_index] = replace(
        current,
        accepted_rows=accepted_rows,
        conflict_rows=current.conflict_rows + 1,
        issues=_issues_with_once(current.issues, code, message, item.row),
    )


def _mark_batch_chunk_failed(
    files: list[ImportFileResult],
    chunk: tuple[_BatchRow, ...],
) -> None:
    for item in chunk:
        current = files[item.file_index]
        files[item.file_index] = replace(
            current,
            failed_rows=current.failed_rows + 1,
            issues=_issues_with_once(
                current.issues,
                "PERSISTENCE_FAILURE",
                "Persistence chunk failed; this row was not committed.",
                item.row,
            ),
        )


def _issues_with_once(
    issues: tuple[ImportIssue, ...],
    code: str,
    message: str,
    row: NormalizedDrawInput,
) -> tuple[ImportIssue, ...]:
    if any(issue.code == code for issue in issues):
        return issues
    return (
        *issues,
        ImportIssue(
            code=code,
            message=message,
            row_number=row.source_row_number,
            member_name=row.source_name,
        ),
    )


def _finalize_batch_file(result: ImportFileResult) -> ImportFileResult:
    if result.status is ImportFileStatus.EXCLUDED:
        return result
    if result.imported_rows:
        status = (
            ImportFileStatus.PARTIAL_SUCCESS
            if result.failed_rows or result.conflict_rows
            else ImportFileStatus.IMPORTED
        )
    elif result.conflict_rows:
        status = ImportFileStatus.CONFLICTED
    elif result.failed_rows:
        status = ImportFileStatus.FAILED
    elif result.duplicate_rows:
        status = ImportFileStatus.DUPLICATE
    else:
        status = result.status
    return replace(result, status=status)


def _draw_record(row: sqlite3.Row | tuple[object, ...]) -> DrawRecord:
    values = tuple(row)
    if len(values) != 12:
        raise _StoredDataError("draw row shape is invalid")
    return DrawRecord(
        internal_id=_positive_integer(values[0], "draw id"),
        lottery_type=_lottery_type(values[1]),
        draw_number=_required_string(values[2], "draw number"),
        draw_date=_date_value(values[3]),
        main_numbers=_number_tuple(values[4], "main numbers"),
        special_numbers=_number_tuple(values[5], "special numbers"),
        normalized_record_hash=_required_string(values[6], "normalized hash"),
        source_name=_optional_string(values[7], "source name"),
        source_reference=_optional_string(values[8], "source reference"),
        ingestion_run_id=_required_string(values[9], "ingestion run id"),
        created_at=_datetime_value(values[10]),
        updated_at=_datetime_value(values[11]),
    )


def _ingestion_run_record(
    row: sqlite3.Row | tuple[object, ...],
) -> IngestionRunRecord:
    values = tuple(row)
    if len(values) != 24:
        raise _StoredDataError("ingestion run row shape is invalid")
    try:
        operation_type = IngestionOperationType(_required_string(values[1], "operation type"))
        status = IngestionRunStatus(_required_string(values[2], "run status"))
    except ValueError as exc:
        raise _StoredDataError("ingestion run enum is invalid") from exc
    return IngestionRunRecord(
        run_id=_required_string(values[0], "run id"),
        operation_type=operation_type,
        status=status,
        lottery_type=_optional_lottery_type(values[3]),
        source_filename=_required_string(values[4], "source filename"),
        source_sha256=_required_string(values[5], "source digest"),
        parser_version=_required_string(values[6], "parser version"),
        provider=_optional_string(values[7], "provider"),
        provider_version=_optional_string(values[8], "provider version"),
        requested_start=_optional_string(values[9], "requested start"),
        requested_end=_optional_string(values[10], "requested end"),
        resolved_start=_optional_string(values[11], "resolved start"),
        resolved_end=_optional_string(values[12], "resolved end"),
        fetched_count=_nonnegative_integer(values[13], "fetched count"),
        total_count=_nonnegative_integer(values[14], "total count"),
        inserted_count=_nonnegative_integer(values[15], "inserted count"),
        skipped_count=_nonnegative_integer(values[16], "skipped count"),
        conflict_count=_nonnegative_integer(values[17], "conflict count"),
        failed_count=_nonnegative_integer(values[18], "failed count"),
        first_draw_number=_optional_string(values[19], "first draw number"),
        last_draw_number=_optional_string(values[20], "last draw number"),
        started_at=_datetime_value(values[21]),
        completed_at=(None if values[22] is None else _datetime_value(values[22])),
        error_summary=_optional_string(values[23], "error summary"),
    )


def _ingestion_item_record(row: sqlite3.Row | tuple[object, ...]) -> IngestionItemRecord:
    values = tuple(row)
    if len(values) != 7:
        raise _StoredDataError("ingestion item row shape is invalid")
    try:
        disposition = IngestionItemDisposition(_required_string(values[3], "disposition"))
    except ValueError as exc:
        raise _StoredDataError("ingestion item disposition is invalid") from exc
    return IngestionItemRecord(
        source_row_number=_positive_integer(values[0], "source row number"),
        lottery_type=_optional_lottery_type(values[1]),
        draw_number=_optional_string(values[2], "draw number"),
        source=_optional_string(values[6], "item source"),
        disposition=disposition,
        normalized_record_hash=_optional_string(values[4], "normalized hash"),
        message=_optional_string(values[5], "item message"),
    )


def _lottery_type(value: object) -> LotteryType:
    try:
        return LotteryType(_required_string(value, "lottery type"))
    except ValueError as exc:
        raise _StoredDataError("lottery type is invalid") from exc


def _optional_lottery_type(value: object) -> LotteryType | None:
    return None if value is None else _lottery_type(value)


def _number_tuple(value: object, label: str) -> tuple[int, ...]:
    if not isinstance(value, str):
        raise _StoredDataError(f"{label} is not text")
    try:
        decoded = cast(object, json.loads(value))
    except (json.JSONDecodeError, TypeError) as exc:
        raise _StoredDataError(f"{label} JSON is invalid") from exc
    if not isinstance(decoded, list):
        raise _StoredDataError(f"{label} JSON is invalid")
    items = cast(list[object], decoded)
    if any(type(item) is not int for item in items):
        raise _StoredDataError(f"{label} JSON is invalid")
    return tuple(cast(int, item) for item in items)


def _date_value(value: object) -> date:
    if not isinstance(value, str):
        raise _StoredDataError("draw date is not text")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise _StoredDataError("draw date is invalid") from exc


def _datetime_value(value: object) -> datetime:
    if not isinstance(value, str):
        raise _StoredDataError("timestamp is not text")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise _StoredDataError("timestamp is invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != UTC.utcoffset(parsed):
        raise _StoredDataError("timestamp is not explicit UTC")
    return parsed


def _required_string(value: object, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise _StoredDataError(f"{label} is invalid")
    return value


def _optional_string(value: object, label: str) -> str | None:
    if value is None:
        return None
    return _required_string(value, label)


def _positive_integer(value: object, label: str) -> int:
    parsed = _nonnegative_integer(value, label)
    if parsed < 1:
        raise _StoredDataError(f"{label} must be positive")
    return parsed


def _nonnegative_integer(value: object, label: str) -> int:
    if type(value) is not int or value < 0:
        raise _StoredDataError(f"{label} must be a nonnegative integer")
    return value


def _total_pages(total_count: int, page_size: int) -> int:
    return 0 if total_count == 0 else (total_count + page_size - 1) // page_size


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _format_utc(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() != UTC.utcoffset(value):
        raise ValueError("timestamp must use UTC")
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _is_busy_error(error: BaseException) -> bool:
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, sqlite3.OperationalError):
            lowered = str(current).casefold()
            if "locked" in lowered or "busy" in lowered:
                return True
        current = current.__cause__
    return False


def _raise_repository_error(error: BaseException) -> Never:
    if _is_busy_error(error):
        raise RepositoryBusyError("Local draw data is temporarily busy") from None
    raise RepositoryUnavailableError("Local draw data is unavailable") from None
