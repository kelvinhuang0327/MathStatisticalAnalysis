"""Read-only experimental results, separate from official rankings."""

# pyright: reportUnusedFunction=false
from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict

from lottolab.infrastructure.persistence.experiment_results_store import ExperimentResultsStore
from lottolab.interfaces.api.draw_data import ApiValidationErrorResponse


class RankingExclusionImportRecord(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    strategy_id: str
    strategy_version: str
    lottery_type: str
    evaluation_window: str
    run_id: str
    exclusion_reason: Literal[
        "NO_MANIFEST",
        "CUTOFF_UNKNOWN",
        "SOURCE_UNKNOWN",
        "CONFIRMED_FUTURE_PARAMETERS",
    ]


class RankingExclusionImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    items: list[RankingExclusionImportRecord]


def create_experiment_results_router() -> APIRouter:
    router = APIRouter()

    @router.post(
        "/api/experiment-results/ranking-exclusions",
        responses={422: {"model": ApiValidationErrorResponse}},
    )
    def import_ranking_exclusions(
        request: RankingExclusionImportRequest,
    ) -> dict[str, int]:
        store = ExperimentResultsStore()
        records = [item.model_dump(mode="json") for item in request.items]
        try:
            store.put_ranking_exclusions(records)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"written": len(records)}

    @router.get("/api/experiment-results", responses={422: {"model": ApiValidationErrorResponse}})
    def list_results(lottery_type: str | None = None, window: str | None = None) -> dict[str, Any]:
        store = ExperimentResultsStore()
        rows = store.list(lottery_type, window)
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
        excluded_rows: list[dict[str, Any]] = []
        for exclusion in store.list_ranking_exclusions(lottery_type, window):
            source_record = json.loads(exclusion["source_record_json"])
            excluded_rows.append(
                {
                    **source_record,
                    "strategy_id": exclusion["strategy_id"],
                    "strategy_version": exclusion["strategy_version"],
                    "lottery_type": exclusion["lottery_type"],
                    "evaluation_window": exclusion["evaluation_window"],
                    "run_id": exclusion["run_id"],
                    "exclusion_reason": exclusion["exclusion_reason"],
                    "result_kind": "RANKING_EXCLUDED",
                    "success_rate": None,
                    "delta": None,
                    "structural_gain": None,
                    "predictive_gain": None,
                }
            )
        return {"items": [*rows, *excluded_rows]}

    return router
