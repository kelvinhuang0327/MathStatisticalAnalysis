"""Read-only HTTP view of the best-known layout win probability and its ceiling.

Answers one lottery and ticket count at a time with exact fractions (as
strings) and their float values. Pure arithmetic over committed layouts and
certificates: no database, no draw history, no generated numbers.
"""

# pyright: reportUnusedFunction=false
# (route handlers are registered by FastAPI decorators, not called by name)

from __future__ import annotations

from fractions import Fraction
from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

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
_ALLOWED_QUERY_FIELDS = frozenset({"lottery", "ticket_count"})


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
        unexpected = sorted(set(request.query_params.keys()) - _ALLOWED_QUERY_FIELDS)
        if unexpected:
            model = ApiValidationErrorResponse(
                error_code="REQUEST_VALIDATION_FAILED",
                message="Request validation failed.",
                fields=[
                    RequestValidationIssueView(location=f"query.{field}", type="extra_forbidden")
                    for field in unexpected
                ],
            )
            return JSONResponse(status_code=422, content=model.model_dump(mode="json"))
        return LayoutWinProbabilityResponse.from_result(
            layout_win_probability(lottery, ticket_count)
        )

    return router


__all__ = [
    "PATH",
    "LayoutWinProbabilityResponse",
    "create_layout_win_probability_router",
]
