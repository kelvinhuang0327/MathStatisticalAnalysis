"""Read-only experimental results, separate from official rankings."""

# pyright: reportUnusedFunction=false
from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from lottolab.infrastructure.persistence.experiment_results_store import ExperimentResultsStore
from lottolab.interfaces.api.draw_data import ApiValidationErrorResponse


def create_experiment_results_router() -> APIRouter:
    router = APIRouter()

    @router.get("/api/experiment-results", responses={422: {"model": ApiValidationErrorResponse}})
    def list_results(lottery_type: str | None = None, window: str | None = None) -> dict[str, Any]:
        rows = ExperimentResultsStore().list(lottery_type, window)
        for row in rows:
            rate = row["success_periods"] / row["evaluated_periods"]
            expected = row["exact_expectation"]
            row.update(
                result_kind="EXPERIMENT",
                success_rate=rate,
                delta=rate - row["baseline_rate"],
                structural_gain=None if expected is None else expected - row["baseline_rate"],
                predictive_gain=None if expected is None else rate - expected,
            )
        return {"items": rows}

    return router
