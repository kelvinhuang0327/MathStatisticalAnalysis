"""Read-only HTTP view of the best-known layout win probability and its ceiling.

Answers one lottery and ticket count at a time, or one lottery's whole 1-20
ticket decision table, with exact fractions (as strings) and their float
values. Pure arithmetic over committed layouts and certificates: no database,
no draw history, no generated numbers.
"""

# pyright: reportUnusedFunction=false
# (route handlers are registered by FastAPI decorators, not called by name)

from __future__ import annotations

from fractions import Fraction
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from lottolab.application.layout_decision_table import (
    LayoutDecisionRow,
    layout_decision_table,
)
from lottolab.application.layout_win_probability import (
    MAX_TICKET_COUNT,
    LayoutCeilingKind,
    LayoutLottery,
    LayoutWinProbability,
    layout_win_probability,
)
from lottolab.interfaces.api.draw_data import (
    ApiValidationErrorResponse,
    RequestValidationIssueView,
)
from lottolab.interfaces.api.strategy_catalog import API_PREFIX

PATH = "/layout-win-probability"
TABLE_PATH = "/layout-win-probability/table"
_ALLOWED_QUERY_FIELDS = frozenset({"lottery", "ticket_count"})
_ALLOWED_TABLE_QUERY_FIELDS = frozenset({"lottery"})


def _fraction_text(value: Fraction | None) -> str | None:
    return None if value is None else f"{value.numerator}/{value.denominator}"


def _float(value: Fraction | None) -> float | None:
    return None if value is None else float(value)


class LayoutWinProbabilityResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    lottery: LayoutLottery
    ticket_count: int
    win_definition: str
    best_known_probability: str | None
    best_known_value: float | None
    best_known_source: str | None
    ceiling_probability: str | None
    ceiling_value: float | None
    ceiling_kind: LayoutCeilingKind | None
    gap_value: float | None

    @classmethod
    def from_result(cls, result: LayoutWinProbability) -> LayoutWinProbabilityResponse:
        return cls(
            lottery=result.lottery,
            ticket_count=result.ticket_count,
            win_definition="ANY_PRIZE",
            best_known_probability=_fraction_text(result.best_known),
            best_known_value=_float(result.best_known),
            best_known_source=result.best_known_source,
            ceiling_probability=_fraction_text(result.ceiling),
            ceiling_value=_float(result.ceiling),
            ceiling_kind=result.ceiling_kind,
            gap_value=_float(result.gap),
        )


class LayoutDecisionTicketView(BaseModel):
    model_config = ConfigDict(frozen=True)

    main_numbers: list[int]
    special_number: int | None


class LayoutDecisionRowView(BaseModel):
    model_config = ConfigDict(frozen=True)

    ticket_count: int
    random_probability: str
    random_value: float
    best_known_probability: str
    best_known_value: float
    best_known_source: str
    structural_gain_value: float
    ceiling_probability: str | None
    ceiling_value: float | None
    ceiling_kind: LayoutCeilingKind | None
    gap_value: float | None
    tickets: list[LayoutDecisionTicketView]

    @classmethod
    def from_row(cls, row: LayoutDecisionRow) -> LayoutDecisionRowView:
        return cls(
            ticket_count=row.ticket_count,
            random_probability=f"{row.random.numerator}/{row.random.denominator}",
            random_value=float(row.random),
            best_known_probability=f"{row.best_known.numerator}/{row.best_known.denominator}",
            best_known_value=float(row.best_known),
            best_known_source=row.source,
            structural_gain_value=float(row.structural_gain),
            ceiling_probability=_fraction_text(row.ceiling),
            ceiling_value=_float(row.ceiling),
            ceiling_kind=row.ceiling_kind,
            gap_value=_float(row.gap),
            tickets=[
                LayoutDecisionTicketView(
                    main_numbers=list(ticket.main_numbers),
                    special_number=ticket.special_number,
                )
                for ticket in row.tickets
            ],
        )


class LayoutDecisionTableResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    lottery: LayoutLottery
    win_definition: str
    rows: list[LayoutDecisionRowView]


def _reject_extra_fields(request: Request, allowed: frozenset[str]) -> JSONResponse | None:
    unexpected = sorted(set(request.query_params.keys()) - allowed)
    if not unexpected:
        return None
    model = ApiValidationErrorResponse(
        error_code="REQUEST_VALIDATION_FAILED",
        message="Request validation failed.",
        fields=[
            RequestValidationIssueView(location=f"query.{field}", type="extra_forbidden")
            for field in unexpected
        ],
    )
    return JSONResponse(status_code=422, content=model.model_dump(mode="json"))


def create_layout_win_probability_router() -> APIRouter:
    router = APIRouter(prefix=API_PREFIX, tags=["layout-win-probability"])

    @router.get(
        PATH,
        response_model=LayoutWinProbabilityResponse,
        responses={422: {"model": ApiValidationErrorResponse}},
        operation_id="queryLayoutWinProbability",
    )
    def query_layout_win_probability(
        request: Request,
        lottery: LayoutLottery,
        ticket_count: Annotated[int, Query(ge=1, le=MAX_TICKET_COUNT)],
    ) -> LayoutWinProbabilityResponse | JSONResponse:
        rejected = _reject_extra_fields(request, _ALLOWED_QUERY_FIELDS)
        if rejected is not None:
            return rejected
        return LayoutWinProbabilityResponse.from_result(
            layout_win_probability(lottery, ticket_count)
        )

    @router.get(
        TABLE_PATH,
        response_model=LayoutDecisionTableResponse,
        responses={422: {"model": ApiValidationErrorResponse}},
        operation_id="queryLayoutDecisionTable",
    )
    def query_layout_decision_table(
        request: Request, lottery: LayoutLottery
    ) -> LayoutDecisionTableResponse | JSONResponse:
        rejected = _reject_extra_fields(request, _ALLOWED_TABLE_QUERY_FIELDS)
        if rejected is not None:
            return rejected
        return LayoutDecisionTableResponse(
            lottery=lottery,
            win_definition="ANY_PRIZE",
            rows=[LayoutDecisionRowView.from_row(row) for row in layout_decision_table(lottery)],
        )

    return router


__all__ = [
    "PATH",
    "TABLE_PATH",
    "LayoutDecisionTableResponse",
    "LayoutWinProbabilityResponse",
    "create_layout_win_probability_router",
]
