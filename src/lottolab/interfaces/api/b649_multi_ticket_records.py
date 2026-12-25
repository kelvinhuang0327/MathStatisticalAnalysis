"""HTTP projection for checksum-pinned B649 multi-ticket history."""

# pyright: reportUnusedFunction=false

from __future__ import annotations

from enum import IntEnum
from typing import Annotated, Literal

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from lottolab.application.biglotto_multi_ticket_records import (
    B649_HISTORY_WINDOWS,
    B649_PREFIX_COUNTS,
    B649_REPRODUCTION_STATUSES,
    B649_RESEARCH_DISCLAIMER_ZH_TW,
    B649_SUCCESS_CRITERIA,
    B649ExactNativeRecord,
    B649ExactNativeRecordQuery,
    B649HistoryWindow,
    B649K5Provenance,
    B649K5Record,
    B649K5Tie,
    B649K5WindowBoundary,
    B649K10Record,
    B649MultiTicketRecord,
    B649MultiTicketRecordQuery,
    B649SuccessCriterion,
    query_b649_exact_native_records,
    query_b649_multi_ticket_records,
)
from lottolab.application.ports import (
    B649ExactNativeRecordReaderFactory,
    B649K5RecordReaderFactory,
    B649K10RecordReaderFactory,
    B649MultiTicketRecordReaderFactory,
)
from lottolab.domain.biglotto_full_strategy_catalog import (
    FullStrategyCatalog,
    ReproductionStatus,
)
from lottolab.infrastructure.b649_packaged_record_bound import packaged_record_bound
from lottolab.interfaces.api.draw_data import ApiValidationErrorResponse
from lottolab.interfaces.api.strategy_catalog import API_PREFIX

SELECTION_END_DESCRIPTION = (
    "Last BIG_LOTTO draw whose results may be shown. Aggregates that include any "
    "later draw are withheld as a whole."
)
HIDDEN_RECORD_DESCRIPTION = (
    "Number of matching records withheld because their totals include draws after "
    "selection_end_draw_id."
)


class B649PrefixCount(IntEnum):
    FIVE = 5
    TEN = 10
    FIFTEEN = 15
    TWENTY = 20


class B649ExactNativeTicketCount(IntEnum):
    TWO = 2
    THREE = 3
    FIVE = 5
    TEN = 10


B649ReproductionStatusFilter = Literal[
    "BACKTESTED",
    "CLOSED_UNEXECUTABLE",
    "DUPLICATE_ALIAS",
]


class B649ResearchProgressView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    total_strategy_count: int
    reproduced_count: int
    backtested_count: int
    closed_count: int
    duplicate_alias_count: int
    owner_decision_required_count: int
    uncompleted_count: int


class B649MultiTicketSummaryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    progress: B649ResearchProgressView
    prefix_counts: list[int]
    windows: list[B649HistoryWindow]
    success_criteria: list[B649SuccessCriterion]
    method_families: list[str]
    reproduction_statuses: list[B649ReproductionStatusFilter]
    catalog_sha256: str
    records_available: bool
    projection_sha256: str | None
    source_report_count: int | None
    metrics_available_strategy_count: int | None
    metrics_unavailable_strategy_count: int | None
    primary_ranking_criterion: Literal["OFFICIAL_ANY_PRIZE"]
    research_disclaimer: str
    selection_end_draw_id: str | None = Field(description=SELECTION_END_DESCRIPTION)
    hidden_record_count: int = Field(description=HIDDEN_RECORD_DESCRIPTION)


class B649OfficialPrizeCountsView(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    first: int
    second: int
    third: int
    fourth: int
    fifth: int
    sixth: int
    seventh: int
    general: int


class B649MultiTicketRecordView(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    strategy_id: str
    strategy_version: str
    legacy_method_id: str
    source_path: str
    method_family: str
    reproduction_status: B649ReproductionStatusFilter
    duplicate_alias_target: str | None
    prefix_count: int
    window: B649HistoryWindow
    criterion: B649SuccessCriterion
    rank: int | None
    official_rank: int | None
    official_any_prize_count: int | None = Field(
        description=(
            "Number of evaluated target draws where at least one ticket in the selected "
            "prefix wins an official BIG_LOTTO prize, including special-number tiers. "
            "Counts target draws, not winning tickets; null when metrics are unavailable."
        )
    )
    official_any_prize_rate: str | None = Field(
        description=(
            "For N=successful_execution_count > 0, official_any_prize_count / "
            "successful_execution_count, rendered to 18 decimal places with half-even "
            "rounding. For N=0 the empirical rate is undefined and returned as null, "
            "with reason NO_SUCCESSFUL_EXECUTIONS_IN_WINDOW; null can also mean "
            "metrics are unavailable."
        )
    )
    official_random_baseline_probability: str | None
    official_random_baseline_delta: str | None
    unranked_reason: str | None
    success_count: int | None
    effective_backtest_draw_count: int | None = Field(
        description=(
            "Raw count of successfully evaluated target draws, matching "
            "successful_execution_count. Older frozen projections stored a reduced "
            "fraction denominator; the reader normalizes those values. Zero means "
            "the empirical historical rate is undefined."
        )
    )
    successful_execution_count: int | None = Field(
        description=(
            "Raw evaluated target-draw count N in the selected window with execution "
            "status == OK, including no-prize outcomes and excluding non-OK or missing "
            "executions. This is the denominator of official_any_prize_rate when N>0. "
            "N=0 means no evaluated draws; null means metrics are unavailable."
        )
    )
    historical_success_rate: str | None
    random_baseline_success_rate: str | None
    random_baseline_rate_difference: str | None
    coverage: str | None
    window_available_draws: int | None = Field(
        description=(
            "Number of source target draws available in the selected window, including "
            "targets with non-OK or missing executions. This is not the official rate "
            "denominator; use successful_execution_count."
        )
    )
    window_requested_draws: int | None
    window_complete: bool | None
    official_prize_counts: B649OfficialPrizeCountsView | None
    no_prize_count: int | None
    report_sha256: str | None
    report_file_sha256: str | None
    catalog_sha256: str
    authority_mode: str | None
    metrics_unavailable_reason: str | None


class B649MultiTicketRecordPageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[B649MultiTicketRecordView]
    total: int
    limit: int
    offset: int
    prefix_count: int
    window: B649HistoryWindow
    criterion: B649SuccessCriterion
    research_disclaimer: str
    selection_end_draw_id: str = Field(description=SELECTION_END_DESCRIPTION)
    hidden_record_count: int = Field(description=HIDDEN_RECORD_DESCRIPTION)


class B649MultiTicketRecordQueryView(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    prefix_count: B649PrefixCount
    window: B649HistoryWindow
    criterion: B649SuccessCriterion
    q: str | None = Field(default=None, min_length=1, max_length=200)
    method_family: str | None = Field(default=None, min_length=1, max_length=200)
    reproduction_status: B649ReproductionStatusFilter | None = None
    limit: int = Field(default=50, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class B649MultiTicketApiErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    error_code: str
    message: str


class B649ExactNativeRecordView(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    strategy_id: str
    strategy_version: str
    legacy_method_id: str
    source_path: str
    method_family: str
    reproduction_status: B649ReproductionStatusFilter
    duplicate_alias_target: str | None
    ticket_count: int
    window: B649HistoryWindow
    criterion: Literal["OFFICIAL_ANY_PRIZE"]
    metric_status: Literal["AVAILABLE", "UNAVAILABLE"]
    rankable: bool
    unavailable_reason: str | None
    metrics_unavailable_reason: str | None
    unranked_reason: str | None
    official_any_prize_count: int | None
    official_any_prize_rate: str | None
    official_random_baseline_probability: str | None
    official_random_baseline_delta: str | None
    coverage: str | None
    official_prize_counts: B649OfficialPrizeCountsView | None
    no_prize_count: int | None
    available_observation_count: int | None
    effective_backtest_draw_count: int | None
    successful_observation_count: int | None
    window_available_draws: int | None
    window_requested_draws: int | None
    window_complete: bool | None
    native_ticket_count_classification: str | None
    authority_mode: str | None
    catalog_sha256: str
    official_rank: None = None


class B649ExactNativeRecordPageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[B649ExactNativeRecordView | B649K10Record]
    total: int
    limit: int
    offset: int
    ticket_count: int
    window: B649HistoryWindow
    criterion: Literal["OFFICIAL_ANY_PRIZE"]
    research_disclaimer: str
    selection_end_draw_id: str = Field(description=SELECTION_END_DESCRIPTION)
    hidden_record_count: int = Field(description=HIDDEN_RECORD_DESCRIPTION)


class B649K5RecordPageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[B649K5Record]
    total: int
    limit: int
    offset: int
    ticket_count: Literal[5]
    window: B649HistoryWindow
    criterion: Literal["OFFICIAL_ANY_PRIZE"]
    research_disclaimer: str
    selection_end_draw_id: str = Field(description=SELECTION_END_DESCRIPTION)
    hidden_record_count: int = Field(description=HIDDEN_RECORD_DESCRIPTION)
    projection_sha256: str
    provenance: B649K5Provenance | None
    window_boundary: B649K5WindowBoundary | None
    ties: list[B649K5Tie]


class B649ExactNativeRecordQueryView(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    ticket_count: B649ExactNativeTicketCount
    window: B649HistoryWindow
    q: str | None = Field(default=None, min_length=1, max_length=200)
    method_family: str | None = Field(default=None, min_length=1, max_length=200)
    reproduction_status: B649ReproductionStatusFilter | None = None
    limit: int = Field(default=50, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class B649ExactNativeApiErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    error_code: str
    message: str


def create_b649_multi_ticket_records_router(
    catalog: FullStrategyCatalog,
    reader_factory: B649MultiTicketRecordReaderFactory | None,
    exact_native_reader_factory: B649ExactNativeRecordReaderFactory | None = None,
    k10_reader_factory: B649K10RecordReaderFactory | None = None,
    k5_reader_factory: B649K5RecordReaderFactory | None = None,
) -> APIRouter:
    """Expose summary and exact-selection queries without eager artifact reads."""

    router = APIRouter(prefix=API_PREFIX, tags=["b649-multi-ticket-records"])

    @router.get(
        "/b649-multi-ticket-records/summary",
        response_model=B649MultiTicketSummaryResponse,
        responses={503: {"model": B649MultiTicketApiErrorResponse}},
        operation_id="getB649MultiTicketRecordSummary",
    )
    def summary() -> B649MultiTicketSummaryResponse | JSONResponse:
        projection_sha256: str | None = None
        source_report_count: int | None = None
        metrics_available_strategy_count: int | None = None
        metrics_unavailable_strategy_count: int | None = None
        records_available = False
        selection_end_draw_id: str | None = None
        hidden_record_count = 0
        if reader_factory is not None:
            try:
                dataset = reader_factory().read()
            except Exception:
                pass
            else:
                try:
                    bound = packaged_record_bound(dataset.projection_sha256)
                except (OSError, ValueError, KeyError):
                    return _unavailable_response()
                selection_end_draw_id = bound.selection_end_draw_id
                if bound.withheld:
                    hidden_record_count = len(dataset.records)
                else:
                    records_available = True
                    projection_sha256 = dataset.projection_sha256
                    source_report_count = dataset.source_report_count
                    quarantined = {
                        row.strategy_id
                        for row in dataset.records
                        if row.metrics_unavailable_reason
                        == "OUTCOME_INFORMED_DESIGN_CHRONOLOGY_UNSAFE"
                    }
                    metrics_available_strategy_count = (
                        dataset.metrics_available_strategy_count - len(quarantined)
                    )
                    metrics_unavailable_strategy_count = (
                        dataset.metrics_unavailable_strategy_count + len(quarantined)
                    )
        progress = catalog.progress
        return B649MultiTicketSummaryResponse(
            progress=B649ResearchProgressView(**progress.canonical_dict()),
            prefix_counts=list(B649_PREFIX_COUNTS),
            windows=list(B649_HISTORY_WINDOWS),
            success_criteria=list(B649_SUCCESS_CRITERIA),
            method_families=sorted({row.method_family for row in catalog.records}),
            reproduction_statuses=[status.value for status in B649_REPRODUCTION_STATUSES],
            catalog_sha256=catalog.catalog_sha256,
            records_available=records_available,
            projection_sha256=projection_sha256,
            source_report_count=source_report_count,
            metrics_available_strategy_count=metrics_available_strategy_count,
            metrics_unavailable_strategy_count=metrics_unavailable_strategy_count,
            primary_ranking_criterion="OFFICIAL_ANY_PRIZE",
            research_disclaimer=B649_RESEARCH_DISCLAIMER_ZH_TW,
            selection_end_draw_id=selection_end_draw_id,
            hidden_record_count=hidden_record_count,
        )

    @router.get(
        "/b649-multi-ticket-records",
        response_model=B649MultiTicketRecordPageResponse,
        responses={
            422: {"model": ApiValidationErrorResponse},
            503: {"model": B649MultiTicketApiErrorResponse},
        },
        operation_id="listB649MultiTicketRecords",
    )
    def records(
        query: Annotated[B649MultiTicketRecordQueryView, Query()],
    ) -> B649MultiTicketRecordPageResponse | JSONResponse:
        if reader_factory is None:
            return _unavailable_response()
        try:
            dataset = reader_factory().read()
            bound = packaged_record_bound(dataset.projection_sha256)
        except Exception:
            return _unavailable_response()
        application_query = B649MultiTicketRecordQuery(
            prefix_count=int(query.prefix_count),
            window=query.window,
            criterion=query.criterion,
            q=query.q,
            method_family=query.method_family,
            reproduction_status=(
                ReproductionStatus(query.reproduction_status)
                if query.reproduction_status is not None
                else None
            ),
            limit=query.limit,
            offset=query.offset,
        )
        page = query_b649_multi_ticket_records(dataset, application_query)
        return B649MultiTicketRecordPageResponse(
            items=[] if bound.withheld else [_record_view(row) for row in page.items],
            total=0 if bound.withheld else page.total,
            limit=page.limit,
            offset=page.offset,
            prefix_count=int(query.prefix_count),
            window=query.window,
            criterion=query.criterion,
            research_disclaimer=B649_RESEARCH_DISCLAIMER_ZH_TW,
            selection_end_draw_id=bound.selection_end_draw_id,
            hidden_record_count=page.total if bound.withheld else 0,
        )

    @router.get(
        "/b649-exact-native-records",
        response_model=B649K5RecordPageResponse | B649ExactNativeRecordPageResponse,
        responses={
            422: {"model": ApiValidationErrorResponse},
            503: {"model": B649ExactNativeApiErrorResponse},
        },
        operation_id="listB649ExactNativeRecords",
    )
    def exact_native_records(
        query: Annotated[B649ExactNativeRecordQueryView, Query()],
    ) -> B649K5RecordPageResponse | B649ExactNativeRecordPageResponse | JSONResponse:
        application_query = B649ExactNativeRecordQuery(
            ticket_count=int(query.ticket_count),
            window=query.window,
            q=query.q,
            method_family=query.method_family,
            reproduction_status=(
                ReproductionStatus(query.reproduction_status)
                if query.reproduction_status is not None
                else None
            ),
            limit=query.limit,
            offset=query.offset,
        )
        if query.ticket_count is B649ExactNativeTicketCount.FIVE:
            try:
                if k5_reader_factory is None:
                    return _exact_native_unavailable_response()
                k5_dataset = k5_reader_factory().read(query.window)
                k5_bound = packaged_record_bound(k5_dataset.projection_sha256)
            except Exception:
                return _exact_native_unavailable_response()
            k5_page = query_b649_exact_native_records(k5_dataset, application_query)
            if k5_bound.withheld:
                # Provenance, boundary and ties also name later draws or their ranks.
                return B649K5RecordPageResponse(
                    items=[], total=0, limit=k5_page.limit, offset=k5_page.offset,
                    ticket_count=5, window=query.window, criterion="OFFICIAL_ANY_PRIZE",
                    research_disclaimer=B649_RESEARCH_DISCLAIMER_ZH_TW,
                    selection_end_draw_id=k5_bound.selection_end_draw_id,
                    hidden_record_count=k5_page.total,
                    projection_sha256=k5_dataset.projection_sha256,
                    provenance=None, window_boundary=None, ties=[],
                )
            k5_items: list[B649K5Record] = []
            for row in k5_page.items:
                assert isinstance(row, B649K5Record)
                k5_items.append(row)
            return B649K5RecordPageResponse(
                items=k5_items, total=k5_page.total, limit=k5_page.limit, offset=k5_page.offset,
                ticket_count=5, window=query.window, criterion="OFFICIAL_ANY_PRIZE",
                research_disclaimer=B649_RESEARCH_DISCLAIMER_ZH_TW,
                selection_end_draw_id=k5_bound.selection_end_draw_id,
                hidden_record_count=0,
                projection_sha256=k5_dataset.projection_sha256,
                provenance=k5_dataset.provenance,
                window_boundary=k5_dataset.window_boundaries[query.window.value],
                ties=list(k5_dataset.ties_by_window[query.window.value]),
            )
        try:
            if query.ticket_count is B649ExactNativeTicketCount.TEN:
                if k10_reader_factory is None:
                    return _exact_native_unavailable_response()
                dataset = k10_reader_factory().read(query.window)
            else:
                if exact_native_reader_factory is None:
                    return _exact_native_unavailable_response()
                dataset = exact_native_reader_factory().read()
            bound = packaged_record_bound(dataset.projection_sha256)
        except Exception:
            return _exact_native_unavailable_response()
        page = query_b649_exact_native_records(dataset, application_query)
        return B649ExactNativeRecordPageResponse(
            items=[
                _exact_native_record_view(row)
                for row in (() if bound.withheld else page.items)
                if not isinstance(row, B649K5Record)
            ],
            total=0 if bound.withheld else page.total,
            limit=page.limit,
            offset=page.offset,
            ticket_count=int(query.ticket_count),
            window=query.window,
            criterion="OFFICIAL_ANY_PRIZE",
            research_disclaimer=B649_RESEARCH_DISCLAIMER_ZH_TW,
            selection_end_draw_id=bound.selection_end_draw_id,
            hidden_record_count=page.total if bound.withheld else 0,
        )

    return router


def _record_view(record: B649MultiTicketRecord) -> B649MultiTicketRecordView:
    return B649MultiTicketRecordView.model_validate(record, from_attributes=True)


def _exact_native_record_view(
    record: B649ExactNativeRecord | B649K10Record,
) -> B649ExactNativeRecordView | B649K10Record:
    if isinstance(record, B649K10Record):
        return record
    return B649ExactNativeRecordView.model_validate(record, from_attributes=True)


def _unavailable_response() -> JSONResponse:
    response = B649MultiTicketApiErrorResponse(
        error_code="B649_MULTI_TICKET_RECORDS_UNAVAILABLE",
        message="The checksum-pinned B649 aggregate record projection is unavailable.",
    )
    return JSONResponse(status_code=503, content=response.model_dump(mode="json"))


def _exact_native_unavailable_response() -> JSONResponse:
    response = B649ExactNativeApiErrorResponse(
        error_code="B649_EXACT_NATIVE_RECORDS_UNAVAILABLE",
        message="The checksum-pinned B649 exact-native record projection is unavailable.",
    )
    return JSONResponse(status_code=503, content=response.model_dump(mode="json"))


__all__ = [
    "B649ExactNativeApiErrorResponse",
    "B649ExactNativeRecordPageResponse",
    "B649ExactNativeRecordView",
    "B649ExactNativeTicketCount",
    "B649MultiTicketApiErrorResponse",
    "B649MultiTicketRecordPageResponse",
    "B649MultiTicketRecordView",
    "B649MultiTicketSummaryResponse",
    "create_b649_multi_ticket_records_router",
]
